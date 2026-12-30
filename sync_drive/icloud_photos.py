"""iCloud Foto's kopieren naar een lokale map (bijvoorbeeld een NAS-share).

Alleen toevoegen: in iCloud wordt niets gewijzigd, en in de doelmap wordt geen
bestaand bestand overschreven of verwijderd. Los van SyncEngine, omdat die op
naam en grootte ontdubbelt en IMG_0001 vaker voorkomt.

    python -m sync_drive.icloud_photos /Volumes/fotos/icloud --dry-run
    python -m sync_drive.icloud_photos /Volumes/fotos/icloud

Wat wel meekomt: het origineel, het filmpje van een Live Photo en de RAW-versie.
Niet: bewerkte versies, verborgen en recent verwijderde foto's, gedeelde albums
en albumindeling. Gebruik daarvoor de export via privacy.apple.com.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import re
import sqlite3
import sys
import unicodedata

BLOCK = 1024 * 1024
VERSIONS = ("original", "alternative", "original_video")
TEMP_SUFFIX = ".wind-deel"


def safe_name(name: str, fallback: str) -> str:
    """Bestandsnaam die ook op Windows en een NAS kan, zonder mappen erin."""
    name = unicodedata.normalize("NFC", name or "")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name:
        name = fallback
    stem, ext = os.path.splitext(name)
    return stem[:150] + ext[:20]


def month_folder(asset) -> str:
    date = asset.asset_date
    if date is None or date.year < 1980:
        return "onbekend"
    return f"{date.year:04d}/{date.month:02d}"


def file_hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


class PhotoBackup:
    def __init__(self, dest: str, database: str, fetch, verify_existing: bool = False):
        """*fetch(url)* geeft de inhoud in blokken."""
        self.dest = os.path.realpath(dest)
        self.fetch = fetch
        self.verify_existing = verify_existing
        self.db = sqlite3.connect(database)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS files(dest TEXT, asset TEXT, version TEXT, "
            "path TEXT, size INTEGER, sha TEXT, PRIMARY KEY(dest, asset, version))")
        self.new = self.present = self.assets = 0
        self.failures: list[tuple[str, str]] = []

    def have(self, asset_id: str, version: str, size) -> bool:
        row = self.db.execute(
            "SELECT path, size, sha FROM files WHERE dest=? AND asset=? AND version=?",
            (self.dest, asset_id, version)).fetchone()
        if not row or (size is not None and row[1] != size):
            return False
        path = os.path.join(self.dest, row[0])
        try:
            if os.path.getsize(path) != row[1]:
                return False
            return not self.verify_existing or file_hash(path) == row[2]
        except OSError:
            return False

    def download(self, resource, temp: str) -> tuple[int, str]:
        digest, size = hashlib.sha256(), 0
        with open(temp, "wb") as handle:
            for block in self.fetch(resource.url):
                handle.write(block)
                digest.update(block)
                size += len(block)
            handle.flush()
            os.fsync(handle.fileno())
        if resource.size is not None and size != resource.size:
            raise OSError(f"onvolledig: {size} van {resource.size} bytes")
        if file_hash(temp) != digest.hexdigest():
            raise OSError("teruglezen geeft een ander controlegetal")
        return size, digest.hexdigest()

    def backup(self, asset) -> None:
        self.assets += 1
        label = str(asset.id)
        temps: list[str] = []
        try:
            label = f"{asset.filename} ({asset.id})"
            resources = {k: v for k, v in asset.resources.items() if k in VERSIONS and v.url}
            if "original" not in resources:
                raise OSError("geen origineel beschikbaar")
            todo = {k: v for k, v in resources.items() if not self.have(asset.id, k, v.size)}
            self.present += len(resources) - len(todo)
            if not todo:
                return
            folder = month_folder(asset)
            os.makedirs(os.path.join(self.dest, folder), exist_ok=True)
            key = hashlib.sha256(str(asset.id).encode()).hexdigest()[:8]

            # Eerst alles van deze foto binnenhalen, dan pas namen kiezen: zo
            # houden een Live Photo en zijn filmpje dezelfde naam.
            got = {}
            for version, resource in todo.items():
                temp = os.path.join(self.dest, folder, f".{key}-{version}{TEMP_SUFFIX}")
                temps.append(temp)
                size, sha = self.download(resource, temp)
                name = safe_name(resource.filename or asset.filename, key)
                got[version] = (temp, name, size, sha)

            for version, path, size, sha in self.place(folder, key, got):
                self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                                (self.dest, asset.id, version, path, size, sha))
            self.db.commit()
        except Exception as error:  # een mislukte foto mag de rest niet stoppen
            if not os.path.isdir(self.dest):
                raise RuntimeError(f"Doelmap niet meer bereikbaar: {self.dest}") from error
            self.failures.append((label, f"{type(error).__name__}: {error}"))
        finally:
            for temp in temps:  # alleen onze eigen tijdelijke bestanden
                if os.path.exists(temp):
                    os.remove(temp)

    def place(self, folder: str, key: str, got: dict):
        """Zet de bestanden op hun naam zonder ooit iets te overschrijven."""
        suffixes = [""] + [f"_{key}"] + [f"_{key}_{n}" for n in range(2, 20)]
        for suffix in suffixes:
            plan, names = [], set()
            for version, (temp, name, size, sha) in got.items():
                stem, ext = os.path.splitext(name)
                name = f"{stem}{suffix}{ext}"
                if name.casefold() in names:
                    name = f"{stem}{suffix}_{version}{ext}"
                names.add(name.casefold())
                target = os.path.join(self.dest, folder, name)
                exists = os.path.lexists(target)
                if exists and not (os.path.isfile(target) and file_hash(target) == sha):
                    break
                plan.append((version, temp, target, f"{folder}/{name}", size, sha, exists))
            else:
                for version, temp, target, relative, size, sha, exists in plan:
                    if exists:
                        self.present += 1
                    else:
                        os.rename(temp, target)
                        self.new += 1
                    yield version, relative, size, sha
                return
        raise OSError("geen vrije bestandsnaam")


def run(libraries: dict, backup: PhotoBackup, limit: int = 0, dry_run: bool = False,
        out=print) -> bool:
    """Loop alle bibliotheken door. Geeft True als aantoonbaar alles binnen is."""
    complete = True
    for name, library in libraries.items():
        album = getattr(library, "all", None)
        if album is None:
            out(f"Bibliotheek '{name}' overgeslagen (gedeelde albums).")
            continue
        seen = 0
        try:
            expected = len(album)
            out(f"Bibliotheek '{name}': {expected} items volgens iCloud.")
            for asset in album:
                seen += 1
                if dry_run:
                    backup.assets += 1
                else:
                    backup.backup(asset)
                if seen % 100 == 0:
                    out(f"  ... {seen}/{expected}: {backup.new} nieuw, "
                        f"{backup.present} al aanwezig, {len(backup.failures)} mislukt")
                if limit and backup.assets >= limit:
                    out(f"Gestopt na {limit} items (--limit).")
                    return False
        except RuntimeError:
            raise
        except Exception as error:
            out(f"Lijst van '{name}' afgebroken: {type(error).__name__}: {error}")
            complete = False
            continue
        if seen < expected:
            out(f"Let op: {seen} van {expected} items ontvangen in '{name}'.")
            complete = False
    return complete and not backup.failures and backup.assets > 0


def login(apple_id: str, cookie_directory: str):
    from pyicloud import PyiCloudService

    os.makedirs(cookie_directory, mode=0o700, exist_ok=True)
    password = os.environ.get("APPLE_PASSWORD") or getpass.getpass("Wachtwoord Apple-account: ")
    api = PyiCloudService(apple_id, password, cookie_directory=cookie_directory)
    if api.requires_2fa:
        if not sys.stdin.isatty():
            raise RuntimeError("iCloud vraagt een code; start dit een keer met de hand.")
        api.request_2fa_code()
        if not api.validate_2fa_code(input("Code van je Apple-apparaat: ").strip()):
            raise RuntimeError("Code niet geaccepteerd.")
        if not api.is_trusted_session:
            api.trust_session()
    return api


def main(argv=None) -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser(description="iCloud Foto's naar een lokale map (alleen toevoegen).")
    parser.add_argument("dest", help="bestaande map, bijvoorbeeld op de NAS")
    parser.add_argument("--apple-id", default=os.environ.get("APPLE_ID"))
    parser.add_argument("--cookie-dir", default=".icloud_cache")
    parser.add_argument("--database", help="voortgang (standaard in --cookie-dir)")
    parser.add_argument("--dry-run", action="store_true", help="alleen tellen")
    parser.add_argument("--limit", type=int, default=0, help="stop na zoveel items (om te proberen)")
    parser.add_argument("--verify", action="store_true", help="controleer ook eerder gekopieerde bestanden")
    args = parser.parse_args(argv)

    # Niet zelf aanmaken: een niet-aangekoppelde NAS zou dan een lokale map worden.
    if not os.path.isdir(args.dest):
        parser.error(f"doelmap bestaat niet: {args.dest}")
    if not args.apple_id:
        parser.error("geef --apple-id of zet APPLE_ID")

    api = login(args.apple_id, args.cookie_dir)

    def fetch(url):
        response = api.photos.session.get(url, stream=True)
        response.raise_for_status()
        yield from response.iter_content(BLOCK)

    database = args.database or os.path.join(args.cookie_dir, "icloud_photos.db")
    backup = PhotoBackup(args.dest, database, fetch, args.verify)
    try:
        complete = run(api.photos.libraries, backup, args.limit, args.dry_run)
    except KeyboardInterrupt:
        print("\nOnderbroken. Start opnieuw om verder te gaan.")
        return 130
    finally:
        backup.db.close()

    print(f"\n{backup.assets} items: {backup.new} bestanden nieuw, {backup.present} al aanwezig, "
          f"{len(backup.failures)} mislukt.")
    if args.dry_run:
        return 0
    if backup.failures:
        log = os.path.join(args.cookie_dir, "icloud_photos_fouten.txt")
        with open(log, "w", encoding="utf-8") as handle:
            handle.writelines(f"{label}\t{reason}\n" for label, reason in backup.failures)
        print(f"Mislukte items: {log}. Start opnieuw om ze nog eens te proberen.")
    if not complete:
        print("Niet aantoonbaar compleet.")
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
