from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import partial
import logging
from pathlib import Path
import sqlite3

from keyring.backends.Windows import WinVaultKeyring

from .files import EXTRACT_ZIPS, FileSafetyError, download_version, validate_destination, version_available
from .itch import ItchClient, ItchError
from .model import Upload, pending_changes
from .store import DownloadRecord, utc_now


SERVICE = "Quick Itch Updater"
LOGGER = logging.getLogger(__name__)


@dataclass
class DownloadResult:
    saved: int = 0
    duplicates: int = 0
    preserved: int = 0
    cleanup_pending: int = 0
    retained_backups: list[Path] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    retryable: list[tuple[int, Upload]] = field(default_factory=list)
    pending: dict = field(default_factory=dict)


@dataclass
class CheckResult:
    pending: dict = field(default_factory=dict)
    errors: list[tuple[str, str]] = field(default_factory=list)
    retained_backups: list[Path] = field(default_factory=list)


def upload_histories(uploads, versions):
    live_ids = {upload.id for upload in uploads}
    name_counts = Counter(upload.filename.casefold() for upload in uploads)
    histories = defaultdict(list)
    retired = {}
    for version in versions:  # Newest save first.
        if version.upload in live_ids:
            histories[version.upload].append(version)
        elif version.current:
            retired.setdefault(version.filename.casefold(), version)
    for upload in uploads:
        name = upload.filename.casefold()
        if not histories[upload.id] and name_counts[name] == 1 and name in retired:
            histories[upload.id].append(retired[name])
    return histories


class Updater:
    def __init__(self, store, credentials=None, client_factory=ItchClient):
        self.store = store
        self.credentials = credentials if credentials is not None else WinVaultKeyring()
        self.client_factory = client_factory

    def connect(self, key):
        with self.client_factory(key) as client:
            account, name = client.profile()
            assets = list(client.owned_assets())
        self.credentials.set_password(SERVICE, str(account), key)
        self.store.import_library(account, assets)
        self.store.set_setting("account", str(account))
        self.store.set_setting(f"name:{account}", name)
        return account, len(assets)

    def client(self, account):
        key = self.credentials.get_password(SERVICE, str(account))
        if not key:
            raise ItchError("Connect your itch.io account in Settings.")
        return self.client_factory(key)

    def refresh_library(self, account):
        with self.client(account) as client:
            if client.profile()[0] != account:
                raise ItchError("The saved key belongs to a different account. Reconnect in Settings.")
            assets = list(client.owned_assets())
        self.store.import_library(account, assets)
        return len(assets)

    def folder(self, row):
        if row.destination:
            return Path(row.destination)
        base = Path(self.store.setting("download_root") or (Path.home() / "GameAssets"))
        return base / row.default_folder

    def _check_asset(self, client, account, asset, retained_backups, *, report=None):
        if report:
            report(asset.title, "Checking pack", 0, None)
        recovery_progress = partial(report, asset.title) if report else None
        try:
            retained_backups.extend(self.store.recover_downloads(account, asset.id, on_stage=recovery_progress))
        except OSError:
            raise FileSafetyError("Windows could not recover a previous download. Close files from this pack and retry.") from None
        if report:
            report(asset.title, "Checking itch.io", 0, None)
        uploads = client.uploads(asset)
        self.store.save_uploads(account, asset.id, uploads)
        return self._pending(account, asset.id, uploads, checked=True, report=report, title=asset.title)

    def change_upload_visibility(self, account, asset, visibility):
        self.store.set_upload_visibility(account, asset, visibility)
        return self._pending(account, asset, self.store.uploads(account, asset) or [])

    def _pending(self, account, asset, uploads, *, checked=False, report=None, title=None):
        if report:
            report(title, "Checking saved files", 0, None)
        saved = {}
        missing = set()
        hidden = self.store.hidden_uploads(account, asset)
        visible = [upload for upload in uploads if upload.id not in hidden]
        histories = upload_histories(uploads, self.store.versions(account, asset))
        for upload in visible:
            revision = upload.revision
            history = histories[upload.id]
            current = [version for version in history if version.current]
            label = f"{title} · {upload.label}" if report else None

            def report_entries(completed, total):
                report(label, "Checking saved files", completed, total, "entries")

            for version in current or history:
                if version.revision == revision and not version_available(
                    version.path, version.manifest, report_entries if report else None
                ):
                    missing.add((upload.id, revision))
                else:
                    saved.setdefault(upload.id, {})[version.revision] = version.size
        if report:
            report(title, "Updating pack status", 0, None)
        changes = pending_changes(visible, saved, missing)
        date = None
        if not uploads:
            status = "No supported files"
        elif not visible:
            status = "All files hidden"
        elif "Files missing locally" in changes.values():
            status = "Files missing locally"
        elif not saved:
            status = "Ready to download"
        elif any(reason != "Possible change" for reason in changes.values()):
            status = "Update available"
        elif changes:
            status = "Possible change"
        else:
            status = "Up to date"
        update_uploads = [upload for upload, reason in changes.items() if reason != "Files missing locally"]
        if checked and update_uploads and status != "Ready to download":
            first_seen = self.store.setting(f"seen:{account}:{asset}")
            revision_set = repr(sorted(upload.revision for upload in update_uploads))
            if revision_set != first_seen:
                date = max((upload.release_at or utc_now()) if upload.build_id else utc_now()
                           for upload in update_uploads)
                self.store.set_setting(f"seen:{account}:{asset}", revision_set)
        self.store.set_status(account, asset, status, date, checked=checked)
        return changes

    def check(self, account, on_stage=None):
        result = CheckResult()
        rows = self.store.library(account, tracked_only=True)
        if not rows:
            return result
        with self.client(account) as client:
            for index, row in enumerate(rows, 1):
                report = partial(on_stage, index, len(rows)) if on_stage else None
                try:
                    result.pending[row.asset.id] = self._check_asset(
                        client, account, row.asset, result.retained_backups, report=report
                    )
                except (ItchError, FileSafetyError) as error:
                    self.store.set_status(account, row.asset.id, "Check failed")
                    result.errors.append((row.asset.title, str(error)))
                    LOGGER.warning("Update check failed for asset %d", row.asset.id)
        return result

    def download_many(self, account, selections, progress=None, on_stage=None):
        """Report transfer bytes via progress and all stages via on_stage.

        Stage callbacks receive the file number, file count, label, stage, completed amount,
        and total (None when unknown). Counts default to bytes; entry counts include the unit.
        """
        result = DownloadResult()
        groups = {}
        for asset, upload in selections:
            groups.setdefault(asset, {})[upload.id] = upload
        total_files = sum(len(group) for group in groups.values())
        file_number = 0
        rows = {row.asset.id: row for row in self.store.library(account, tracked_only=True)}
        with self.client(account) as client:
            for asset, selected in groups.items():
                row = rows.get(asset)
                if row is None:
                    result.errors.extend((upload.label, "Enable tracking for this pack before downloading.")
                                         for upload in selected.values())
                    result.pending[asset] = {}
                    file_number += len(selected)
                    continue
                report = partial(on_stage, file_number + 1, total_files) if on_stage else None
                if report:
                    report(row.asset.title, "Checking download folder", 0, None)
                try:
                    destination = validate_destination(self.folder(row))
                    changes = self._check_asset(client, account, row.asset, result.retained_backups, report=report)
                except (ItchError, FileSafetyError) as error:
                    result.errors.extend((upload.label, str(error)) for upload in selected.values())
                    result.retryable.extend((asset, upload) for upload in selected.values())
                    file_number += len(selected)
                    continue
                except OSError:
                    result.errors.extend((upload.label, "Windows could not verify the download folder.")
                                         for upload in selected.values())
                    result.retryable.extend((asset, upload) for upload in selected.values())
                    file_number += len(selected)
                    continue
                current = {upload.revision: upload for upload in changes}
                catalog = self.store.uploads(account, asset)
                mode = row.storage_mode or self.store.setting("storage_mode") or EXTRACT_ZIPS
                for selected_upload in selected.values():
                    file_number += 1
                    upload = current.get(selected_upload.revision)
                    if upload is None:
                        result.errors.append((selected_upload.label,
                                              "This file is hidden, is already saved, or changed on itch.io."))
                        continue
                    file_stage = partial(on_stage, file_number, total_files, upload.label) if on_stage else None

                    def transfer_progress(received, total):
                        if progress:
                            progress(file_number, total_files, upload.label, received, total)
                        if file_stage:
                            file_stage("Downloading", received, total)

                    transfer_progress(0, None)
                    try:
                        earlier = upload_histories(catalog, self.store.versions(account, asset))[upload.id]
                        predecessor = earlier[0] if earlier and earlier[0].upload != upload.id else None
                        download = download_version(
                            client, upload, destination, earlier, transfer_progress, mode,
                            record=DownloadRecord(self.store, account, asset, upload, predecessor),
                            on_stage=file_stage,
                        )
                    except (ItchError, FileSafetyError) as error:
                        message = str(error)
                    except OSError:
                        message = "Windows could not save or extract this file."
                    except sqlite3.Error:
                        message = "Could not record the download. Check for updates and retry."
                    else:
                        result.saved += int(download.created)
                        result.duplicates += int(not download.created)
                        result.preserved += int(download.preserved)
                        result.cleanup_pending += int(download.cleanup_pending)
                        if download.retained_backup is not None:
                            result.retained_backups.append(download.retained_backup)
                        continue
                    result.errors.append((upload.label, message))
                    result.retryable.append((asset, upload))
                report = partial(on_stage, file_number, total_files) if on_stage else None
                result.pending[asset] = self._pending(account, asset, self.store.uploads(account, asset),
                                                      report=report, title=row.asset.title)
        return result
