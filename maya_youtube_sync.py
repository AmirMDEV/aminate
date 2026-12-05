"""Timeline mapping and bookmark data for Aminate's YouTube reference."""

from __future__ import absolute_import, division, print_function

import math
import io
import json
import re
import threading
import uuid

try:
    from http.server import BaseHTTPRequestHandler, HTTPServer
except ImportError:
    from BaseHTTPServer import BaseHTTPRequestHandler, HTTPServer

try:
    from urllib.parse import parse_qs, urlparse
except ImportError:
    from urlparse import parse_qs, urlparse


_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def video_id(value):
    """Extract an ID from a supported YouTube URL or a bare ID."""
    value = (value or "").strip()
    if _VIDEO_ID.match(value):
        return value
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Enter a YouTube URL or video ID.")
    host = (parsed.hostname or "").lower().rstrip(".")
    parts = [part for part in parsed.path.split("/") if part]
    result = ""
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        if parsed.path == "/watch":
            result = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in ("embed", "shorts", "live"):
            result = parts[1]
    elif host in ("youtu.be", "www.youtu.be") and len(parts) == 1:
        result = parts[0]
    if not _VIDEO_ID.match(result):
        raise ValueError("Enter a valid YouTube video URL or ID.")
    return result


def video_time(maya_frame, anchor_frame, anchor_seconds, fps):
    """Map Maya time to video seconds, without silently clamping it."""
    numbers = [float(maya_frame), float(anchor_frame), float(anchor_seconds), float(fps)]
    if not all(math.isfinite(value) for value in numbers) or numbers[3] <= 0:
        raise ValueError("Frame, video time and frame rate must be finite; frame rate must be positive.")
    return numbers[2] + (numbers[0] - numbers[1]) / numbers[3]


def bookmark(name, frame, seconds):
    """Create an independent bookmark of the aligned Maya and video positions."""
    name = (name or "").strip()
    frame, seconds = float(frame), float(seconds)
    if not name or not math.isfinite(frame) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("A bookmark needs a name and valid frame and video time.")
    return {"name": name, "frame": frame, "seconds": seconds}


def check_bookmark_alignment(frame, seconds, anchor_frame, anchor_seconds, fps):
    """Avoid saving a stale player position after Maya moves to a new frame."""
    expected = video_time(frame, anchor_frame, anchor_seconds, fps)
    if seconds is None or not math.isfinite(float(seconds)) or abs(float(seconds) - expected) > 0.5 / float(fps):
        raise ValueError("Wait for YouTube to catch up, or use Sync Current Positions before saving.")


def bookmark_export(vid, items):
    """Build a versioned, portable bookmark file for one YouTube video."""
    vid = video_id(vid)
    return {"format": "aminate-youtube-bookmarks", "version": 1, "video_id": vid,
            "bookmarks": [bookmark(item["name"], item["frame"], item["seconds"]) for item in items]}


def bookmark_import(payload, current_video, existing):
    """Validate the whole file before returning a deduplicated bookmark list."""
    if not isinstance(payload, dict) or payload.get("format") != "aminate-youtube-bookmarks" or payload.get("version") != 1:
        raise ValueError("This is not a supported Aminate bookmark file.")
    if payload.get("video_id") != video_id(current_video):
        raise ValueError("Load the YouTube video matching this bookmark file first.")
    items = payload.get("bookmarks")
    if not isinstance(items, list) or len(items) > 10000:
        raise ValueError("The bookmark file has an invalid bookmark list.")
    try:
        incoming = [bookmark(item["name"], item["frame"], item["seconds"]) for item in items]
    except (TypeError, KeyError, ValueError, AttributeError):
        raise ValueError("The bookmark file contains invalid bookmarks.")
    merged = list(existing)
    for item in incoming:
        if item not in merged:
            merged.append(item)
    return merged


def adjacent_bookmark(items, current_frame, direction):
    """Return the closest bookmark strictly before or after a Maya frame."""
    current_frame = float(current_frame)
    if direction not in (-1, 1) or not math.isfinite(current_frame):
        raise ValueError("A finite frame and direction are required.")
    candidates = [(index, item) for index, item in enumerate(items)
                  if (item["frame"] - current_frame) * direction > 1e-7]
    if not candidates:
        return None
    return min(candidates, key=lambda pair: abs(pair[1]["frame"] - current_frame))[0]


def _player_html(vid):
    # The video ID is validated and JSON encoded, never interpolated as code.
    return ("""<!doctype html><html><head><meta name="referrer" content="strict-origin-when-cross-origin">
<style>html,body,#player{margin:0;width:100%;height:100%;background:#111}</style></head>
<body><div id="player"></div><script src="https://www.youtube.com/iframe_api"></script>
<script>
let player=null, ready=false, error=null, pendingTime=null;
function onYouTubeIframeAPIReady(){player=new YT.Player('player',{videoId:VIDEO_ID,
  playerVars:{playsinline:1,origin:location.origin},events:{
    onReady:function(){ready=true},onError:function(e){error=e.data},
    onStateChange:function(e){if(e.data===2 && pendingTime!==null){let t=pendingTime;pendingTime=null;player.seekTo(t,true)}}
  }});}
function state(){return JSON.stringify({ready:ready,error:error,
  time:ready?player.getCurrentTime():null,duration:ready?player.getDuration():null,
  state:ready?player.getPlayerState():null});}
function seek(t){if(!ready)return false;if(player.getPlayerState()===2){player.seekTo(t,true)}
  else{pendingTime=t;player.pauseVideo()}return true;}
</script></body></html>""").replace("VIDEO_ID", json.dumps(vid))


class _PlayerServer(object):
    """Serve one public embed on loopback so YouTube receives a real origin."""
    def __init__(self, vid):
        path = "/" + uuid.uuid4().hex
        payload = _player_html(vid).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != path:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, name="AminateYouTubePlayer")
        self.thread.daemon = True
        self.thread.start()
        self.url = "http://127.0.0.1:{0}{1}".format(self.server.server_port, path)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


try:
    from PySide6 import QtCore, QtWidgets
except ImportError:
    try:
        from PySide2 import QtCore, QtWidgets
    except ImportError:
        QtCore = QtWidgets = None


if QtWidgets:
    class YouTubeSyncWidget(QtWidgets.QGroupBox):
        """Embedded player, timeline alignment and per-video bookmarks."""
        def __init__(self, cmds, fps, parent=None):
            super(YouTubeSyncWidget, self).__init__("YouTube Reference", parent)
            self.cmds, self.fps = cmds, fps
            self.settings = QtCore.QSettings("Aminate", "YouTubeReference")
            self.server = None
            self.web = None
            self.vid = ""
            self.anchor_frame = self.anchor_seconds = None
            self.last_frame = None
            self.player_state = None
            self.request_pending = False
            self.generation = 0
            self.bookmarks = []
            self._build()
            self.timer = QtCore.QTimer(self)
            self.timer.setInterval(100)
            self.timer.timeout.connect(self._tick)
            self.timer.start()
            self.destroyed.connect(self._cleanup)

        def _build(self):
            layout = QtWidgets.QVBoxLayout(self)
            row = QtWidgets.QHBoxLayout()
            self.url = QtWidgets.QLineEdit()
            self.url.setPlaceholderText("YouTube URL or video ID")
            self.load_button = QtWidgets.QPushButton("Load")
            self.load_button.clicked.connect(self._load)
            row.addWidget(self.url, 1)
            row.addWidget(self.load_button)
            layout.addLayout(row)
            self.player_host = QtWidgets.QVBoxLayout()
            layout.addLayout(self.player_host)
            self.frame_label = QtWidgets.QLabel("Maya frame: — | YouTube: —")
            layout.addWidget(self.frame_label)
            self.align = QtWidgets.QPushButton("Sync Current Positions")
            self.align.setToolTip("Pause and position the YouTube video, then align it with Maya's current frame.")
            self.align.clicked.connect(self._align)
            layout.addWidget(self.align)
            self.follow = QtWidgets.QCheckBox("Follow Maya timeline")
            self.follow.setChecked(True)
            layout.addWidget(self.follow)
            note = QtWidgets.QLabel("YouTube seeking may land on a nearby keyframe. The displayed time is the player's reported position.")
            note.setWordWrap(True)
            layout.addWidget(note)
            self.list = QtWidgets.QListWidget()
            self.list.setMaximumHeight(110)
            self.list.itemDoubleClicked.connect(lambda _item: self._jump())
            layout.addWidget(self.list)
            buttons = QtWidgets.QGridLayout()
            actions = (("Add Bookmark", self._add), ("Previous", lambda: self._step(-1)),
                       ("Next", lambda: self._step(1)), ("Jump", self._jump), ("Remove", self._remove),
                       ("Export Bookmarks", self._export_bookmarks), ("Import Bookmarks", self._import_bookmarks))
            for index, (label, callback) in enumerate(actions):
                button = QtWidgets.QPushButton(label)
                button.clicked.connect(callback)
                buttons.addWidget(button, index // 3, index % 3)
            layout.addLayout(buttons)
            self.status = QtWidgets.QLabel("Load a YouTube video to start.")
            self.status.setWordWrap(True)
            layout.addWidget(self.status)

        def _load(self):
            try:
                vid = video_id(self.url.text())
                try:
                    from PySide6.QtWebEngineWidgets import QWebEngineView
                except ImportError:
                    from PySide2.QtWebEngineWidgets import QWebEngineView
                server = _PlayerServer(vid)
            except Exception as exc:
                self.status.setText("Could not open YouTube: {0}".format(exc))
                return
            previous_server = self.server
            self.server, self.vid = server, vid
            self.generation += 1
            self.anchor_frame = self.anchor_seconds = self.last_frame = None
            self.player_state = None
            self.request_pending = False
            if self.web is None:
                self.web = QWebEngineView(self)
                self.web.setMinimumSize(200, 200)
                self.web.setMinimumHeight(220)
                self.player_host.addWidget(self.web)
                self.web.loadFinished.connect(self._loaded)
            self.web.load(QtCore.QUrl(server.url))
            if previous_server is not None:
                previous_server.close()
            self._restore_bookmarks()
            self.status.setText("Loading video. Pause it and align the two playheads.")

        def _loaded(self, ok):
            if not ok:
                self.status.setText("Could not load the YouTube player. Check the connection and try again.")

        def _state(self, callback):
            if self.web is None:
                return
            generation = self.generation
            def received(value):
                if generation != self.generation:
                    return
                try:
                    state = json.loads(value) if value else None
                except (TypeError, ValueError):
                    state = None
                callback(state)
            self.web.page().runJavaScript("typeof state === 'function' ? state() : null", 0, received)

        def _tick(self):
            if self.web is None or self.request_pending:
                return
            self.request_pending = True
            self._state(self._received_state)

        def _received_state(self, state):
            self.request_pending = False
            if not state:
                return
            self.player_state = state
            frame = float(self.cmds.currentTime(query=True))
            seconds = state.get("time")
            self.frame_label.setText("Maya frame: {0:g} | YouTube: {1}".format(
                frame, "—" if seconds is None else "{0:.3f} s".format(seconds)))
            if state.get("error") is not None:
                self.status.setText("YouTube player error {0}. This video may not allow embedding.".format(state["error"]))
                return
            if (not state.get("ready") or not self.follow.isChecked() or self.anchor_frame is None
                    or frame == self.last_frame):
                return
            target = video_time(frame, self.anchor_frame, self.anchor_seconds, self.fps())
            duration = state.get("duration") or 0
            self.last_frame = frame
            if target < 0 or (duration and target > duration):
                self.status.setText("Maya frame is outside this video's duration.")
                return
            self.web.page().runJavaScript("seek({0!r})".format(target))
            self.status.setText("Requested {0:.3f} s; the YouTube player may seek to a nearby keyframe.".format(target))

        def _align(self):
            if self.web is None:
                self.status.setText("Load a YouTube video first.")
                return
            def align_state(state):
                if not state or not state.get("ready") or state.get("time") is None:
                    self.status.setText("Wait for the YouTube player to load.")
                    return
                if state.get("state") != 2:
                    self.status.setText("Pause the YouTube video at the desired position first.")
                    return
                self.anchor_frame = float(self.cmds.currentTime(query=True))
                self.anchor_seconds = float(state["time"])
                self.last_frame = self.anchor_frame
                self.status.setText("Aligned Maya frame {0:g} with {1:.3f} s.".format(self.anchor_frame, self.anchor_seconds))
            self._state(align_state)

        def _save_bookmarks(self):
            self.settings.setValue("bookmarks/" + self.vid, json.dumps(self.bookmarks))
            self.settings.sync()

        def _restore_bookmarks(self):
            try:
                stored = json.loads(self.settings.value("bookmarks/" + self.vid, "[]"))
                self.bookmarks = [bookmark(item["name"], item["frame"], item["seconds"]) for item in stored]
            except (ValueError, TypeError, KeyError):
                self.bookmarks = []
                self.status.setText("Could not read saved bookmarks for this video.")
            self._refresh_bookmarks()

        def _refresh_bookmarks(self):
            self.list.clear()
            for item in self.bookmarks:
                self.list.addItem("{0} — frame {1:g} / {2:.3f} s".format(item["name"], item["frame"], item["seconds"]))

        def _add(self):
            if self.web is None:
                self.status.setText("Load a YouTube video first.")
                return
            name, ok = QtWidgets.QInputDialog.getText(self, "Add Bookmark", "Bookmark name:")
            if not ok:
                return
            def add_state(state):
                try:
                    if not state or not state.get("ready") or state.get("state") != 2:
                        raise ValueError("Pause the loaded video before saving a bookmark.")
                    frame = self.cmds.currentTime(query=True)
                    if self.follow.isChecked() and self.anchor_frame is not None:
                        check_bookmark_alignment(frame, state.get("time"), self.anchor_frame,
                                                 self.anchor_seconds, self.fps())
                    item = bookmark(name, frame, state["time"])
                    self.bookmarks.append(item)
                    self._save_bookmarks()
                    self._refresh_bookmarks()
                    self.list.setCurrentRow(len(self.bookmarks) - 1)
                    self.status.setText("Bookmark saved.")
                except ValueError as exc:
                    self.status.setText(str(exc))
            self._state(add_state)

        def _jump(self):
            row = self.list.currentRow()
            if not (0 <= row < len(self.bookmarks)) or self.web is None:
                return
            item = self.bookmarks[row]
            def jump_state(state):
                if not state or not state.get("ready") or state.get("state") not in (1, 2):
                    self.status.setText("Play or pause the loaded video before jumping to a bookmark.")
                    return
                self.anchor_frame, self.anchor_seconds = item["frame"], item["seconds"]
                self.last_frame = item["frame"]
                self.cmds.currentTime(item["frame"], edit=True)
                self.web.page().runJavaScript("seek({0!r})".format(item["seconds"]))
                self.status.setText("Jumped to bookmark; YouTube may seek to a nearby keyframe.")
            self._state(jump_state)

        def _step(self, direction):
            row = adjacent_bookmark(self.bookmarks, self.cmds.currentTime(query=True), direction)
            if row is None:
                self.status.setText("No {0} bookmark on the Maya timeline.".format("earlier" if direction < 0 else "later"))
                return
            self.list.setCurrentRow(row)
            self._jump()

        def _remove(self):
            row = self.list.currentRow()
            if 0 <= row < len(self.bookmarks):
                del self.bookmarks[row]
                self._save_bookmarks()
                self._refresh_bookmarks()

        def _export_bookmarks(self):
            if not self.vid or not self.bookmarks:
                self.status.setText("Load a video and add bookmarks before exporting.")
                return
            path, _selected = QtWidgets.QFileDialog.getSaveFileName(
                self, "Export YouTube Bookmarks", "aminate-{0}-bookmarks.json".format(self.vid), "JSON files (*.json)")
            if not path:
                return
            try:
                payload = json.dumps(bookmark_export(self.vid, self.bookmarks), ensure_ascii=False, indent=2)
                output = QtCore.QSaveFile(path)
                if not output.open(QtCore.QIODevice.WriteOnly):
                    raise OSError(output.errorString())
                data = payload.encode("utf-8")
                if output.write(data) != len(data) or not output.commit():
                    raise OSError(output.errorString())
                self.status.setText("Bookmarks exported.")
            except (OSError, ValueError, TypeError) as exc:
                self.status.setText("Could not export bookmarks: {0}".format(exc))

        def _import_bookmarks(self):
            if not self.vid:
                self.status.setText("Load the matching YouTube video before importing bookmarks.")
                return
            path, _selected = QtWidgets.QFileDialog.getOpenFileName(self, "Import YouTube Bookmarks", "", "JSON files (*.json)")
            if not path:
                return
            try:
                with io.open(path, "r", encoding="utf-8") as source:
                    raw = source.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError("The bookmark file is too large.")
                merged = bookmark_import(json.loads(raw), self.vid, self.bookmarks)
                count = len(merged) - len(self.bookmarks)
                self.bookmarks = merged
                self._save_bookmarks()
                self._refresh_bookmarks()
                self.status.setText("Imported {0} new bookmark(s).".format(count))
            except (OSError, ValueError, TypeError) as exc:
                self.status.setText("Could not import bookmarks: {0}".format(exc))

        def _cleanup(self, *_args):
            if self.server is not None:
                self.server.close()
                self.server = None
