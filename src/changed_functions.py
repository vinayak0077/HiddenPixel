# Reference only: the changed parts of app.py (already applied in the new app.py).
# Also changed: DESTINATIONS = ("save", "stage")
#               from types import SimpleNamespace

def _under_work(path):
    """True only if path really is inside PROJECT_ROOT/work (links resolved)."""
    root, real = _norm(_work_dir()), _norm(path)
    return real != root and _is_within(real, root)

    def _launch(self, kind, prefix, secret, args):
        """Create the output folder and Status, then run the job in a thread."""
        task_id = uuid.uuid4().hex[:8]
        out_dir = None
        try:
            if kind == "decode":
                # Private staging: files move on only after the SHA-256 check passed.
                out_dir = os.path.join(_decode_work_dir(), DECODE_WORK_PREFIX + task_id)
                os.makedirs(out_dir)
            elif args.get("destination") == "stage":
                # Temporary name: the file ID is only known after encoding.
                # Not added to _created: only the upload may delete this folder.
                out_dir = os.path.join(_work_dir(), UPLOAD_PREFIX + task_id)
                os.makedirs(out_dir)
            else:
                out_dir = os.path.join(self._location, "%s%s" % (prefix, task_id))
                os.makedirs(out_dir)
                self._roots.add(_norm(self._location))
                self._created.append(out_dir)      # recorded before any work starts
            dl = kind == "decode" and args.get("source", {}).get("type") == "video_id"
            st = vv_status.Status(str(self._state_dir / "status.json"), kind,
                                  upload=False, download=dl)
            st.add_redaction(secret.get())
            self._status, self._outputs = st, None
        except Exception as exc:  # noqa: BLE001
            secret.clear()
            self._end()
            return {"ok": False, "error": "Could not start: %s" % type(exc).__name__}
        threading.Thread(target=self._run_job, args=(kind, st, secret, out_dir, args),
                         daemon=True, name="job-" + task_id).start()
        return {"ok": True, "task_id": task_id}

    def _run_job(self, kind, st, secret, out_dir, args):
        prog = _Progress(st, kind)
        try:
            from video_vault import pipeline      # late: the window opens even if it breaks
            if kind == "encode":
                res = pipeline.encode(args["inputs"], out_dir, secret.get(),
                                      compress=args["compress"], upload_mode="manual",
                                      progress=prog)
                prog.complete_all()
                destination = args.get("destination", "save")
                if destination == "stage":
                    file_id = getattr(res, "file_id", None)
                    if not file_id:
                        with open(res.manifest_path, "r", encoding="utf-8") as f:
                            file_id = json.load(f).get("file_id")
                    if not isinstance(file_id, str) or not FILE_ID_RE.fullmatch(file_id):
                        raise ValueError("encode result has no usable file ID; files kept in " + out_dir)
                    final = os.path.join(_work_dir(), file_id)
                    if os.path.lexists(final):
                        raise FileExistsError("%s already exists; new files kept in %s"
                                              % (final, out_dir))
                    os.rename(out_dir, final)
                    moved = {n: os.path.join(final, Path(getattr(res, n)).name)
                             for n in ("master_path", "upload_path", "manifest_path")}
                    res = SimpleNamespace(frame_count=res.frame_count, file_id=file_id, **moved)
                    out_dir = final
                self._outputs = {"dir": out_dir, "warnings": [],
                                 "files": [Path(res.master_path).name, Path(res.upload_path).name,
                                           Path(res.manifest_path).name]}
                st.finish(True, "Encoded %d frames. Master video, upload copy and manifest saved."
                          % res.frame_count)
                policy = "delete_after_upload" if destination == "stage" else "keep"
                self._log_encode(st, secret, res, args["inputs"], policy)   # after status is done
            else:
                src = args["source"]
                dl_dir = None
                try:                               # out_dir is private staging, always removed
                    try:
                        if src["type"] == "video_id":
                            dl_dir = tempfile.mkdtemp(prefix="vv_dl_", dir=_decode_work_dir())
                            video = self._download(src["value"], dl_dir, st)
                        else:
                            video = src["value"]
                        res = pipeline.decode(video, out_dir, secret.get(), progress=prog)
                    finally:
                        if dl_dir:                 # the download is large; never keep it
                            shutil.rmtree(dl_dir, ignore_errors=True)
                    if res.missing_chunks:
                        st.set_missing_chunks(res.missing_chunks)
                    self._outputs = {"dir": None, "files": [], "warnings": list(res.warnings)}
                    if res.ok:                     # pipeline.decode verified the SHA-256
                        try:
                            folder, files, message = self._place_restored(
                                out_dir, getattr(res, "file_id", None), args.get("save_folder"))
                        except _Refused as exc:
                            st.fail(prog.current_key, str(exc))
                        else:
                            prog.complete_all()
                            self._outputs.update(dir=folder, files=files)
                            st.finish(True, message, verified=True)
                    else:
                        st.fail(prog.current_key, secret.scrub(res.message) or "Failed")
                finally:
                    shutil.rmtree(out_dir, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001 - every failure goes to the page
            msg = secret.scrub("%s: %s" % (type(exc).__name__, exc))[:300]
            log.error("%s job failed: %s", kind, type(exc).__name__)
            try:
                st.fail(prog.current_key, msg)
            except Exception:  # noqa: BLE001
                log.error("could not record failure")
            if kind == "decode":
                self._drop_if_empty(out_dir)
        finally:
            try:
                st.flush()
            except Exception:  # noqa: BLE001
                pass
            secret.clear()
            self._end()

    def _delete_work_copy(self, entry_id, upload_path):
        """Call only after set_video_id succeeded. Returns a warning string or None."""
        folder = os.path.dirname(upload_path)
        try:
            entry = uploads_log.get_entry(entry_id, path=_log_path()) or {}
            if entry.get("local_policy") != "delete_after_upload":
                return None
            name = os.path.basename(folder)
            if (os.path.islink(folder)
                    or os.path.dirname(_norm(folder)) != _norm(_work_dir())
                    or _norm(folder) == _norm(config.VIEWER_DIR)
                    or not (name == entry.get("file_id") or name.startswith(UPLOAD_PREFIX))
                    or not all(_under_work(p) for p in _files_under(folder))):
                return None                       # not a staged copy: never touched
            shutil.rmtree(folder)
        except Exception as exc:  # noqa: BLE001 - the upload itself succeeded
            return "Uploaded, but could not delete the local files (%s). Check %s" % (
                type(exc).__name__, folder)
        return None

    def start_encode(self, inputs, passphrase, upload_mode="A", compress=True,
                     destination="save", privacy="unlisted", account_label=""):
        if destination in ("upload", "both"):
            return {"ok": False, "error": "Upload from the Upload tab."}
        if destination not in DESTINATIONS:
            return {"ok": False, "error": "Destination must be save or stage."}
        if destination == "save" and not self._location:
            return {"ok": False, "error": "Choose a location first."}
        if not isinstance(inputs, (list, tuple)) or not inputs:
            return {"ok": False, "error": "Add at least one file, folder or zip."}
        paths = [os.path.abspath(str(p)) for p in inputs]
        missing = [p for p in paths if not os.path.exists(p)]
        if missing:
            return {"ok": False, "error": "Not found: %s" % missing[0]}
        if not isinstance(passphrase, str) or not passphrase:
            return {"ok": False, "error": "Enter a passphrase."}
        if upload_mode != "A":
            return {"ok": False, "error": "Only mode A (save files for manual upload) is available yet."}
        if destination == "stage":
            try:
                os.makedirs(_work_dir(), exist_ok=True)
                err = _validate_location(_work_dir())
            except OSError:
                err = "The work folder is not writable."
        else:
            err = _validate_location(self._location)
        if err:
            return {"ok": False, "error": err}
        if not self._begin():
            return {"ok": False, "error": "A job is already running."}
        secret = _Secret(passphrase)
        passphrase = None
        return self._launch("encode", ENCODE_PREFIX, secret,
                            {"inputs": paths, "compress": bool(compress),
                             "destination": destination})

    def _find_upload_file(self, entry):
        """The log keeps only the file name, so look in this program's encode folders."""
        name = os.path.basename(entry.get("local_file_name") or "")
        if not name.endswith(".upload.mp4"):
            return None
        file_id = entry.get("file_id")
        if isinstance(file_id, str) and FILE_ID_RE.fullmatch(file_id):   # "stage"
            staged = Path(_work_dir()) / file_id / name
            if staged.is_file():
                return str(staged)
        entry_id = entry.get("id") or entry.get("entry_id")
        for folder in Path(_work_dir()).glob(UPLOAD_PREFIX + "*"):   # older "upload only" runs
            try:
                if ((folder / ENTRY_MARKER).read_text(encoding="utf-8") == entry_id
                        and (folder / name).is_file()):
                    return str(folder / name)
            except OSError:
                pass
        folders = [Path(p) for p in self._created]
        if self._location:
            folders += Path(self._location).glob(ENCODE_PREFIX + "*")
        size = entry.get("file_size_bytes")
        return next((str(f / name) for f in folders
                     if (f / name).is_file()
                     and size in (None, (f / name).stat().st_size)), None)

    def list_uploadable(self):
        try:
            out = []
            for e in reversed(uploads_log.list_entries(path=_log_path())):
                if e.get("video_id"):
                    continue
                path = self._find_upload_file(e)
                if path is None:
                    continue
                out.append({"entry_id": e.get("id") or e.get("entry_id"),
                            "title": e.get("title"),
                            "local_file_name": e.get("local_file_name"),
                            "file_size_bytes": e.get("file_size_bytes"),
                            "date": e.get("date"),
                            "local_policy": e.get("local_policy", "keep"),
                            "in_work": _under_work(path)})
            return {"ok": True, "entries": out}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)

    def start_upload(self, entry_id, log_title, privacy="unlisted", account_label="",
                     delete_local=None):
        reserved = False
        try:
            if not isinstance(entry_id, str) or not entry_id.strip():
                return {"ok": False, "error": "Missing entry id."}
            entry = uploads_log.get_entry(entry_id, path=_log_path())
            if not entry:
                return {"ok": False, "error": "No such log entry."}
            if entry.get("video_id"):
                return {"ok": False, "error": "This vault is already uploaded."}
            if not isinstance(log_title, str) or not log_title.strip():
                return {"ok": False, "error": "Title cannot be empty."}
            log_title = log_title.strip()
            if len(log_title) > MAX_TITLE_LEN:
                return {"ok": False, "error": "Title is too long (max %d characters)." % MAX_TITLE_LEN}
            if privacy is None:
                privacy = "unlisted"
            if privacy not in self._UP_PRIVACY:
                return {"ok": False, "error": "Privacy must be unlisted, private or public."}
            if not isinstance(account_label, str) or not account_label.strip():
                return {"ok": False, "error": "Choose a YouTube account."}
            account_label = account_label.strip()
            if delete_local is not None and not isinstance(delete_local, bool):
                return {"ok": False, "error": "delete_local must be true or false."}
            file_id = entry.get("file_id")
            if not isinstance(file_id, str) or not file_id.strip():
                return {"ok": False, "error": "This log entry has no file ID."}
            upload_path = self._find_upload_file(entry)
            if upload_path is None:
                return {"ok": False, "error": "Upload file not found. Choose the location "
                                              "where it was encoded."}
            import youtube_auth
            try:
                youtube_auth.get_credentials(account_label)
            except youtube_auth.AuthNeeded as exc:
                return {"ok": False, "error": str(exc)}

            suffix = " \u00b7 " + file_id[:8]
            yt_title = log_title[:MAX_TITLE_LEN - len(suffix)].rstrip() + suffix
            description = "Video Vault archive. ID %s." % file_id

            with self._up_lock:
                if self._up["state"] == "uploading":
                    return {"ok": False, "error": "An upload is already running."}
                if not self._begin():            # also blocks encode/delete during the upload
                    return {"ok": False, "error": "A job is already running."}
                reserved = True
                self._up.update(state="uploading", bytes_sent=0,
                                total_bytes=os.path.getsize(upload_path),
                                video_id=None, url=None, error=None, warning=None)
            try:
                uploads_log.update_title(entry_id, log_title, path=_log_path())
                if delete_local is not None:      # None: keep the entry's own policy
                    uploads_log.update_policy(
                        entry_id, "delete_after_upload" if delete_local else "keep",
                        path=_log_path())
            except Exception:
                with self._up_lock:
                    self._up["state"] = "idle"
                raise
            threading.Thread(target=self._upload_worker, daemon=True,
                             args=(entry_id, upload_path, yt_title, description,
                                   account_label, privacy)).start()
            reserved = False                      # the worker now owns the job lock
            return {"ok": True, "started": True}
        except Exception as exc:  # noqa: BLE001
            return _log_error(exc)
        finally:
            if reserved:
                self._end()
