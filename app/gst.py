"""GStreamer playback backend: hardware-decoded, zero-copy DRM-plane video.

Replaces the former mpv/JSON-IPC backend. On the Pi 3 the path that actually
plays 1080p smoothly is the V4L2 hardware H.264 decoder (v4l2h264dec, rank
primary+1 so it auto-plugs) feeding a DRM hardware plane via kmssink — the
zero-copy scanout that mpv's vo=drm overlay could not do (its atomic commit was
rejected by vc4 with EINVAL). GStreamer's kmssink performs that commit, proven
by scripts/gst-test.sh, so we drive a GStreamer pipeline directly via PyGObject.

  * Video + audio: playbin3 with video-sink=kmssink. playbin gives us native
    volume, seeking (used for in/out trim), position/duration queries and EOS.
  * Still images: a small `... ! imagefreeze ! videoconvert ! kmssink` pipeline
    held for the item's display duration.

Only one pipeline holds the DRM plane at a time; the other is forced to NULL
(which releases it) before the active one starts. End-of-stream on the bus is
surfaced to listeners as {"event": "end-file", "reason": "eof"} — the exact
contract PlayerEngine consumed from mpv, so the playlist engine is unchanged in
spirit.
"""
import os
import subprocess
import threading
import time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GLib, GstVideo  # noqa: E402
from fractions import Fraction  # noqa: E402

from . import config, media, nrk  # noqa: E402

Gst.init(None)

# Live streams start clock-synced (sync=true) so GStreamer aligns audio/video
# from the first frames, then flip to sync=false after this many seconds to
# free-float smoothly (the live clock is too jittery to keep syncing to without
# dropouts). The first few seconds are drop-free, so the flip happens before any
# starvation would begin.
STREAM_SYNC_HOLD_S = 3.0
# Optional extra audio delay (ms) applied after the flip, as a manual nudge if
# the auto-alignment leaves a residual offset. Overridden by stream_av_delay_ms.
STREAM_AV_DELAY_MS = 0

# ---- picture geometry ------------------------------------------------------
# Some screens (LED walls, odd panels) show only part of the HDMI picture, and
# some content (a logo) arrives in the wrong shape. The geometry setting places
# the picture as a rectangle on the screen, in % of the screen:
#   w, h   = picture width / height, in % of its natural fit on the screen
#            (100/100 = what plays untouched: as large as fits, own shape)
#   cx, cy = where the picture's centre is (50/50 = centred)
# The picture may be larger than the screen (zoom past the edges) and w/h may
# differ (stretch/squeeze). It costs nothing per frame: the part outside the
# screen is cut off with videocrop, which kmssink takes as crop metadata
# (no copy), the stretch is a pixel-aspect-ratio change, and the DRM plane
# scales the rest (kmssink's render rectangle).
DEFAULT_GEOMETRY = {"w": 100.0, "h": 100.0, "cx": 50.0, "cy": 50.0, "rot": 0}
GEOM_MIN, GEOM_MAX = 5.0, 400.0
GEOM_OVERLAP = 2.0       # % of the picture that must stay on screen
NATIVE_VIDEO_FLAG = 0x40  # playbin: no software convert around our filter


_GEOM_LOG = os.path.join(config.DATA_DIR, "geometry.log")


def glog(msg):
    """Geometry diagnostics to a small file (stdout goes to the TV console)."""
    try:
        if os.path.exists(_GEOM_LOG) and os.path.getsize(_GEOM_LOG) > 200000:
            os.replace(_GEOM_LOG, _GEOM_LOG + ".1")
        with open(_GEOM_LOG, "a") as fh:
            fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def clean_geometry(g):
    """Clamp a geometry dict so the picture is sane and still on screen."""
    g = g or {}
    def num(k):
        try:
            v = float(g.get(k, DEFAULT_GEOMETRY[k]))
        except (TypeError, ValueError):
            v = DEFAULT_GEOMETRY[k]
        return v if v == v else DEFAULT_GEOMETRY[k]     # NaN -> default
    w = max(GEOM_MIN, min(GEOM_MAX, num("w")))
    h = max(GEOM_MIN, min(GEOM_MAX, num("h")))
    cx = max(-w / 2 + GEOM_OVERLAP, min(100 + w / 2 - GEOM_OVERLAP, num("cx")))
    cy = max(-h / 2 + GEOM_OVERLAP, min(100 + h / 2 - GEOM_OVERLAP, num("cy")))
    return {"w": round(w, 2), "h": round(h, 2), "cx": round(cx, 2), "cy": round(cy, 2),
            "rot": clean_rotation(g.get("rot"))}


def geometry_layout(g, sw, sh, W, H, spar=1.0):
    """For a sw x sh source (pixel aspect spar) on a W x H screen: (crop l, r,
    t, b in source pixels, pixel-aspect-ratio Fraction or None, visible rect
    x, y, w, h)."""
    dw = sw * spar                       # source shape as displayed
    fit = min(W / dw, H / float(sh))     # natural fit, like kmssink untouched
    rw, rh = dw * fit * g["w"] / 100.0, sh * fit * g["h"] / 100.0
    rx, ry = W * g["cx"] / 100.0 - rw / 2, H * g["cy"] / 100.0 - rh / 2
    vx0, vy0 = max(0.0, rx), max(0.0, ry)
    vx1, vy1 = min(float(W), rx + rw), min(float(H), ry + rh)
    even = lambda v: max(0, int(v) & ~1)   # chroma-safe crop offsets
    l = even((vx0 - rx) / rw * sw)
    r = even((rx + rw - vx1) / rw * sw)
    t = even((vy0 - ry) / rh * sh)
    b = even((ry + rh - vy1) / rh * sh)
    l, r = min(l, sw - 16), min(r, max(0, sw - 16 - l))
    t, b = min(t, sh - 16), min(b, max(0, sh - 16 - t))
    cw, ch = sw - l - r, sh - t - b
    vis = (int(round(vx0)), int(round(vy0)),
           max(2, int(round(vx1 - vx0))), max(2, int(round(vy1 - vy0))))
    # stretch: make the cropped picture's shape equal the visible rectangle's
    par = Fraction((vis[2] * ch) / float(vis[3] * cw)).limit_denominator(5000)
    if all(g[k] == DEFAULT_GEOMETRY[k] for k in ("w", "h", "cx", "cy")):
        par = None
    return (l, r, t, b), par, vis


# ---- picture rotation -----------------------------------------------------
# Part of the geometry ("rot", degrees clockwise), so it can be set for the
# whole screen or per item: the picture is turned first, then zoomed/placed on
# the screen like any other. 180 is free: the DRM plane flips the picture in
# hardware (kmssink plane property). 90/270 need a software videoflip —
# negligible for still images (turned once, before imagefreeze) but ~30 fps max
# for 1080p video on the Pi 3, so video may stutter.
ROTATIONS = (0, 90, 180, 270)
_DRM_ROTATE = {0: 1, 90: 1, 180: 4, 270: 1}          # DRM_MODE_ROTATE_0 / _180
_FLIP_METHOD = {90: "clockwise", 270: "counterclockwise"}


def clean_rotation(r):
    try:
        r = int(round(float(r))) % 360
    except (TypeError, ValueError):
        return 0
    return r if r in ROTATIONS else 0


def rotated_layout(g, sw, sh, W, H, spar, rot):
    """geometry_layout for a turned picture. sw x sh is the frame as it reaches
    the geometry filter: for 90/270 already turned by videoflip, so nothing
    changes. For 180 the plane turns the frame after the crop, so the part cut
    off at the screen's left is the frame's right: swap the crop sides."""
    (l, r, t, b), par, vis = geometry_layout(g, sw, sh, W, H, spar)
    if rot == 180:
        l, r, t, b = r, l, b, t
    return (l, r, t, b), par, vis


class GstPlayer:
    """Owns the GStreamer pipelines and exposes mpv-style playback primitives."""

    def __init__(self, log=print):
        self.log = log
        self.event_handlers = []          # list of callables(event_dict)
        self._lock = threading.RLock()
        self.playbin = None               # reused playbin3 for video/audio
        self.imgpipe = None               # per-image pipeline (rebuilt each time)
        self._active_bus = None           # bus the watcher polls
        self._gen = 0                     # cancels stale image timers
        self._img_timer = None
        self._cur_path = None             # source file currently shown
        self._cur_start = 0.0             # trim-in offset, for screenshots
        self._cur_kind = None
        self._volume = 100                # last requested volume (0..100)
        self._audio_device = None         # ALSA device, or None = playbin default
        self._paused = False
        self._stop = False
        self._watcher = None
        self._asink = None                   # alsasink element (clock-sync toggle)
        self._adelay = None                  # queue before the sink (A/V delay)
        self._av_delay_ms = STREAM_AV_DELAY_MS
        self._sync_timer = None              # flips stream audio to free-float
        self._shot_lock = threading.Lock()   # single-flight HDMI snapshots
        self._img_shown_path = None          # file on the live image pipeline
        self._vid_loaded = None              # (path, start, end) on the live playbin
        self._geom = dict(DEFAULT_GEOMETRY)  # see DEFAULT_GEOMETRY
        self._vfilter = None                 # geometry filter on the playbin, once needed
        self._ifilter = None                 # geometry filter of the live image pipeline
        self._disp = (1920, 1080)            # last real display size seen
        self._pb_rot = 0                     # rotation the playbin was built with
        self._img_rot = 0                    # rotation of the live image pipeline

    # ---- lifecycle --------------------------------------------------------
    def start(self):
        self._stop = False
        self._blank_console()
        try:
            cfg = config.load()["settings"]
            self.set_audio_device(cfg.get("audio_out"))
            self.set_av_delay(cfg.get("stream_av_delay_ms"))
            self._geom = clean_geometry(cfg.get("geometry"))
        except Exception:
            pass
        self._build_playbin()
        self._watcher = threading.Thread(target=self._watch_bus, daemon=True)
        self._watcher.start()

    def _blank_console(self):
        """Clear the text console and hide its cursor so the bare framebuffer
        shows black, not boot/login text. kmssink briefly releases the DRM plane
        between items; with the console buffer emptied, that gap shows black
        instead of flashing the terminal. Runs as the tty1 session owner."""
        for dev in ("/dev/tty1", "/dev/tty0"):
            try:
                with open(dev, "w") as t:
                    # home, clear screen, clear scrollback, hide cursor
                    t.write("\033[H\033[2J\033[3J\033[?25l")
                    t.flush()
                return
            except Exception:
                continue

    def _build_playbin(self):
        pb = Gst.ElementFactory.make("playbin3", "player")
        if pb is None:
            self.log("playbin3 unavailable")
            return
        vsink = self._kmssink("vsink")
        if vsink is not None:
            vsink.set_property("enable-last-sample", True)  # for cheap snapshots
            pb.set_property("video-sink", vsink)
        asink = self._make_audio_sink()
        if asink is not None:
            pb.set_property("audio-sink", asink)
        self.playbin = pb
        self._pb_rot = self._rot
        self._vfilter = None

    def _kmssink(self, name=None):
        """kmssink with the plane rotation set explicitly. The rotation stays on
        the DRM plane after a pipeline goes away, so every sink must set it (an
        un-rotated sink would otherwise inherit an old 180)."""
        sink = Gst.ElementFactory.make("kmssink", name)
        if sink is not None:
            self._rotate_sink(sink)
        return sink

    def _rotate_sink(self, sink):
        try:
            sink.set_property("plane-properties", Gst.Structure.new_from_string(
                "plane,rotation=(int)%d" % _DRM_ROTATE[self._rot]))
        except Exception as e:  # noqa
            self.log("rotation: %s" % e)

    def _flip_desc(self):
        m = _FLIP_METHOD.get(self._rot)
        return ("videoconvert ! videoflip method=%s ! " % m) if m else ""

    @property
    def _rot(self):
        return self._geom.get("rot", 0)

    def _needs_vfilter(self):
        return self._geom != DEFAULT_GEOMETRY or self._rot in _FLIP_METHOD

    def _make_audio_sink(self):
        """Build the audio sink as `queue ! alsasink` so load() can toggle
        clock-sync and an A/V delay per item (streams play sync=false, which
        needs a small audio delay to match video). Falls back to playbin's
        default sink if alsasink is absent."""
        sink = Gst.ElementFactory.make("alsasink", None)
        if sink is None:
            self.log("alsasink unavailable (install gstreamer1.0-alsa); "
                     "using default audio output")
            self._asink = self._adelay = None
            return None
        if self._audio_device:
            sink.set_property("device", self._audio_device)
        q = Gst.ElementFactory.make("queue", None)
        q.set_property("max-size-time", 10 * Gst.SECOND)
        q.set_property("max-size-bytes", 0)
        q.set_property("max-size-buffers", 0)
        binn = Gst.Bin.new("asinkbin")
        binn.add(q)
        binn.add(sink)
        q.link(sink)
        binn.add_pad(Gst.GhostPad.new("sink", q.get_static_pad("sink")))
        self._asink = sink
        self._adelay = q
        return binn

    def restart(self):
        """Tear down and rebuild the pipelines (e.g. after a wedged sink)."""
        with self._lock:
            self._stop_video()
            self._stop_image()
            if self.playbin is not None:
                self.playbin.set_state(Gst.State.NULL)
            self._build_playbin()

    def is_alive(self):
        return self.playbin is not None

    def splash(self, text):
        """Show `text` (white on black) on the HDMI output until the next load()
        — used at boot to display the web-interface URL. Holds the DRM plane via
        its own pipeline (stored as imgpipe, so the next load() tears it down)."""
        with self._lock:
            self._cancel_image_timer()
            self._stop_video()
            self._stop_image()
            self._cur_kind = "splash"
            self._cur_path = None
            try:
                pipe = Gst.parse_launch(
                    "videotestsrc pattern=black is-live=true ! "
                    "video/x-raw,width=1280,height=720,framerate=10/1 ! "
                    "textoverlay name=t valignment=center halignment=center "
                    'line-alignment=center font-desc="Sans, 20" ! %s'
                    'kmssink name=k' % self._flip_desc())
            except Exception as e:  # noqa
                self.log("splash pipeline failed: %s" % e)
                return
            pipe.get_by_name("t").set_property("text", text)
            self._rotate_sink(pipe.get_by_name("k"))
            self.imgpipe = pipe
            self._active_bus = pipe.get_bus()
            pipe.set_state(Gst.State.PLAYING)

    def blank(self):
        """Show a solid black frame on the HDMI output until the next load().
        Holds the DRM plane with a black pipeline (like splash) rather than just
        releasing it, so the panel is guaranteed black instead of whatever the
        plane/console last showed. Stored as imgpipe, so load() tears it down."""
        with self._lock:
            self._cancel_image_timer()
            self._stop_video()
            self._stop_image()
            self._cur_kind = "blank"
            self._cur_path = None
            self._paused = False
            try:
                pipe = Gst.parse_launch(
                    "videotestsrc pattern=black is-live=true ! "
                    "video/x-raw,width=1280,height=720,framerate=1/1 ! kmssink name=k")
            except Exception as e:  # noqa
                self.log("blank pipeline failed: %s" % e)
                self._active_bus = None
                return
            self._rotate_sink(pipe.get_by_name("k"))
            self.imgpipe = pipe
            self._active_bus = pipe.get_bus()
            pipe.set_state(Gst.State.PLAYING)

    # ---- loading / playback ----------------------------------------------
    def load(self, src, *, kind, start=0.0, end=None, hold=None, subtitles=False):
        """Show `src`. kind: 'image' freezes a frame for `hold` seconds;
        'stream' plays a live URL (optionally auto-advancing after `hold`,
        subtitles on/off); anything else plays a local video/audio file, trimmed
        to [start, end]."""
        with self._lock:
            self._cancel_image_timer()
            self._cur_path = src
            self._cur_start = float(start or 0.0)
            self._cur_kind = kind
            self._paused = False
            if kind == "image":
                self._stop_video()
                self._play_image(src, hold)
            elif kind == "stream":
                self._stop_image()
                self._play_video(src, 0.0, None, is_url=True, subtitles=subtitles)
                if hold:                         # live stream, advance after N s
                    self._arm_image_timer(hold)
            else:
                self._stop_image()
                if not self._replay_video(src, self._cur_start, end):
                    self._play_video(src, self._cur_start, end)

    _TEXT_FLAG = 1 << 2                           # GST_PLAY_FLAG_TEXT

    def _play_video(self, src, start, end, is_url=False, subtitles=False):
        pb = self.playbin
        if pb is None:
            return
        if is_url:                                # subtitles on/off for streams
            flags = pb.get_property("flags")
            flags = (flags | self._TEXT_FLAG) if subtitles else (flags & ~self._TEXT_FLAG)
            pb.set_property("flags", flags)
        # Start clock-synced so A/V aligns from the first frames. Streams then
        # flip to sync=false after STREAM_SYNC_HOLD_S (see _arm_sync_flip): a
        # live clock is too jittery to keep syncing to (causes dropouts), but by
        # then the alignment is established and audio free-floats from it. Local
        # files stay synced for the whole playback.
        if self._asink is not None:
            self._asink.set_property("sync", True)
        if self._adelay is not None:
            self._adelay.set_property(
                "min-threshold-time", self._av_delay_ms * Gst.MSECOND if is_url else 0)
        self._vid_loaded = None
        if self._pb_rot != self._rot:
            # the plane rotation is set when kmssink starts and videoflip sits
            # in the filter: a different rotation needs a fresh playbin
            pb.set_state(Gst.State.NULL)
            self._build_playbin()
            pb = self.playbin
            if pb is None:
                return
            if is_url:
                flags = pb.get_property("flags")
                flags = (flags | self._TEXT_FLAG) if subtitles else (flags & ~self._TEXT_FLAG)
                pb.set_property("flags", flags)
        pb.set_state(Gst.State.READY)            # flush any previous stream
        # The geometry filter goes in only once the picture has been moved or
        # reshaped (or the screen is on its side), so the untouched setup keeps
        # its proven video path.
        if self._vfilter is None and self._needs_vfilter():
            self._vfilter = self._make_geom_filter(pb.get_property("video-sink"),
                                                   flip=True)
            pb.set_property("video-filter", self._vfilter["bin"])
            pb.set_property("flags", pb.get_property("flags") | NATIVE_VIDEO_FLAG)
        pb.set_property("uri", src if is_url else Gst.filename_to_uri(src))
        pb.set_state(Gst.State.PAUSED)
        pb.get_state((20 if is_url else 5) * Gst.SECOND)   # wait for preroll
        if self._vfilter is not None:
            self._apply_geom(self._vfilter)
        if not is_url and (start > 0 or end is not None):
            flags = Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE
            stop_type = Gst.SeekType.SET if end is not None else Gst.SeekType.NONE
            stop_ns = int(float(end) * Gst.SECOND) if end is not None else -1
            pb.seek(1.0, Gst.Format.TIME, flags,
                    Gst.SeekType.SET, int(start * Gst.SECOND), stop_type, stop_ns)
        pb.set_property("volume", self._volume / 100.0)
        self._active_bus = pb.get_bus()
        pb.set_state(Gst.State.PLAYING)
        if is_url:
            self._arm_sync_flip()
        else:
            self._vid_loaded = (src, start, end)

    def _replay_video(self, src, start, end):
        """Loop the file that is already on the playbin by seeking back to its
        start instead of reloading it. _play_video drops the playbin to READY,
        which makes kmssink release the DRM plane — a black flash on every loop
        of the same video. A flushing seek keeps the pipeline (and the last
        frame on screen) alive until the first frame of the next pass arrives.
        Returns False if there is nothing to reuse, so load() does a full load."""
        pb = self.playbin
        if (pb is None or self._vid_loaded != (src, start, end)
                or self._pb_rot != self._rot):
            return False
        flags = Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE
        stop_type = Gst.SeekType.SET if end is not None else Gst.SeekType.NONE
        stop_ns = int(float(end) * Gst.SECOND) if end is not None else -1
        if not pb.seek(1.0, Gst.Format.TIME, flags,
                       Gst.SeekType.SET, int(start * Gst.SECOND), stop_type, stop_ns):
            self.log("loop seek failed; reloading %s" % os.path.basename(src))
            return False
        pb.set_property("volume", self._volume / 100.0)
        pb.set_state(Gst.State.PLAYING)          # in case it was paused
        if self._vfilter is not None:            # next item may differ in shape
            self._apply_geom(self._vfilter, only_if_changed=True)
        return True

    def _arm_sync_flip(self):
        """After a short synced hold, flip the audio sink to free-float so a live
        stream plays smoothly without re-syncing to its jittery clock."""
        gen = self._gen
        def flip():
            if gen != self._gen or self._asink is None:
                return
            self._asink.set_property("sync", False)
            self.log("stream audio: free-floating (sync off)")
        t = threading.Timer(STREAM_SYNC_HOLD_S, flip)
        t.daemon = True
        self._sync_timer = t
        t.start()

    def _play_image(self, path, dur):
        # If this exact still image is already on a live pipeline, don't rebuild:
        # imagefreeze holds the frame indefinitely, so tearing the pipeline down
        # and building a new one every `dur` seconds is pointless and harmful —
        # it churns the kmssink/DRM plane, orphaning pipelines (leaking threads/
        # fds/memory to an eventual OOM) and can wedge HDMI. Just re-arm the
        # advance timer so multi-item playlists still rotate.
        if (self.imgpipe is not None and self._img_shown_path == path
                and self._img_rot == self._rot):
            if self._ifilter is not None:
                self._apply_geom(self._ifilter, only_if_changed=True)
            self._arm_image_timer(dur)
            return
        self._stop_image()   # switching images: fully tear the previous one down
        pipe = Gst.Pipeline.new("imgpipe")
        src = Gst.ElementFactory.make("filesrc", None)
        dec = Gst.ElementFactory.make("decodebin", None)
        freeze = Gst.ElementFactory.make("imagefreeze", None)
        conv = Gst.ElementFactory.make("videoconvert", None)
        sink = self._kmssink()
        if not all([pipe, src, dec, freeze, conv, sink]):
            self.log("image pipeline: missing element")
            return
        src.set_property("location", path)
        filt = self._make_geom_filter(sink)
        for e in (src, dec, freeze, conv, filt["bin"], sink):
            pipe.add(e)
        head = freeze                    # where decodebin's pad links
        if self._rot in _FLIP_METHOD:    # rotate the still once, not per frame
            conv0 = Gst.ElementFactory.make("videoconvert", None)
            flip = Gst.ElementFactory.make("videoflip", None)
            flip.set_property("method", _FLIP_METHOD[self._rot])
            pipe.add(conv0)
            pipe.add(flip)
            conv0.link(flip)
            flip.link(freeze)
            head = conv0
        src.link(dec)
        freeze.link(conv)
        conv.link(filt["bin"])
        filt["bin"].link(sink)
        self._ifilter = filt
        # decodebin exposes its src pad only once the image type is known
        dec.connect("pad-added",
                    lambda _dbin, pad: pad.link(head.get_static_pad("sink")))
        self.imgpipe = pipe
        self._img_shown_path = path
        self._img_rot = self._rot
        self._active_bus = pipe.get_bus()
        pipe.set_state(Gst.State.PLAYING)
        self._geom_when_running(pipe, filt)
        # images don't EOS (imagefreeze loops); advance via a timer instead
        self._arm_image_timer(dur)

    def _arm_image_timer(self, dur):
        try:
            dur = float(dur) if dur else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        if dur <= 0:
            return
        gen = self._gen
        t = threading.Timer(dur, self._image_elapsed, args=(gen,))
        t.daemon = True
        self._img_timer = t
        t.start()

    def _image_elapsed(self, gen):
        if gen != self._gen:
            return
        self._emit({"event": "end-file", "reason": "eof"})

    def _cancel_image_timer(self):
        self._gen += 1
        if self._img_timer is not None:
            self._img_timer.cancel()
            self._img_timer = None
        if self._sync_timer is not None:
            self._sync_timer.cancel()
            self._sync_timer = None

    def _stop_video(self):
        self._vid_loaded = None
        if self.playbin is not None:
            self.playbin.set_state(Gst.State.NULL)

    def _stop_image(self):
        if self.imgpipe is not None:
            self.imgpipe.set_state(Gst.State.NULL)
            self.imgpipe = None
        self._img_shown_path = None
        self._ifilter = None

    # ---- picture geometry --------------------------------------------------
    def get_geometry(self):
        return dict(self._geom)

    def use_geometry(self, g):
        """Geometry for the next load() (a playlist item's own, or the
        screen's). Nothing on screen changes until that load."""
        with self._lock:
            self._geom = clean_geometry(g)

    def set_geometry(self, g):
        """Apply a new geometry to what is on screen now. Returns (geometry,
        needs_reload): a playing video without the filter yet must be reloaded
        once to get it."""
        with self._lock:
            self._geom = clean_geometry(g)
            for f in (self._ifilter, self._vfilter):
                if f is not None:
                    self._apply_geom(f)
            kind = self._cur_kind
            video = kind not in (None, "image", "blank", "splash")
            needs_reload = ((video and ((self._vfilter is None and self._needs_vfilter())
                                        or self._pb_rot != self._rot))
                            or (kind == "image" and self._img_rot != self._rot))
            if needs_reload:
                self._vid_loaded = None      # force a full load, not a loop-seek
            return dict(self._geom), needs_reload

    def _geom_when_running(self, pipe, f):
        """Apply the geometry once `pipe` has started showing. Never from inside
        the streaming thread or before the sink is up: that is the path that
        left the screen black when the player started with a saved geometry."""
        if self._geom == DEFAULT_GEOMETRY:
            return
        def run():
            ret = pipe.get_state(5 * Gst.SECOND)[0]
            time.sleep(0.3)
            with self._lock:
                if f is self._ifilter:
                    glog("image running (%s), applying" % ret.value_nick)
                    self._apply_geom(f)
        threading.Thread(target=run, daemon=True).start()

    def _make_geom_filter(self, sink, flip=False):
        """videocrop ! capssetter in a bin; filled in when the source size is
        known (caps) and again whenever the geometry changes. flip = put the
        screen rotation's videoflip in front (video; images flip before
        imagefreeze instead)."""
        binn = Gst.Bin.new(None)
        crop = Gst.ElementFactory.make("videocrop", None)
        par = Gst.ElementFactory.make("capssetter", None)
        par.set_property("caps", Gst.Caps.from_string("video/x-raw"))
        binn.add(crop)
        binn.add(par)
        crop.link(par)
        head = crop
        if flip and self._rot in _FLIP_METHOD:
            vf = Gst.ElementFactory.make("videoflip", None)
            vf.set_property("method", _FLIP_METHOD[self._rot])
            binn.add(vf)
            vf.link(crop)
            head = vf
        binn.add_pad(Gst.GhostPad.new("sink", head.get_static_pad("sink")))
        binn.add_pad(Gst.GhostPad.new("src", par.get_static_pad("src")))
        f = {"bin": binn, "crop": crop, "par": par, "sink": sink, "src": None,
             "rot": self._rot}             # rotation the filter's pipeline has

        def on_event(pad, info):
            ev = info.get_event()
            if ev.type == Gst.EventType.CAPS:
                s = ev.parse_caps().get_structure(0)
                ok_w, w = s.get_int("width")
                ok_h, h = s.get_int("height")
                ok_p, pn, pd = s.get_fraction("pixel-aspect-ratio")
                spar = (pn / float(pd)) if ok_p and pn and pd else 1.0
                if ok_w and ok_h and (w, h, spar) != f["src"]:
                    f["src"] = (w, h, spar)
                    glog("caps %dx%d par %.3f" % (w, h, spar))
            return Gst.PadProbeReturn.OK
        crop.get_static_pad("sink").add_probe(
            Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)
        return f

    def _display_size(self, sink):
        try:
            W = int(sink.get_property("display-width") or 0)
            H = int(sink.get_property("display-height") or 0)
        except Exception:
            W = H = 0
        if W and H:
            self._disp = (W, H)
        return self._disp

    def _apply_geom(self, f, quiet=False, only_if_changed=False):
        """Set crop, aspect and render rectangle for one filter. quiet = called
        from the caps probe, where the new caps are about to flow anyway."""
        if f["src"] is None:
            return
        key = (tuple(sorted(self._geom.items())), f["src"])
        if only_if_changed and f.get("applied") == key:
            return
        f["applied"] = key
        W, H = self._display_size(f["sink"])
        sw, sh, spar = f["src"]
        (l, r, t, b), par, vis = rotated_layout(self._geom, sw, sh, W, H, spar,
                                                f["rot"])
        glog("apply %s built-rot %d src %dx%d disp %dx%d crop %s par %s rect %s" % (
            self._geom, f["rot"], sw, sh, W, H, (l, r, t, b), par, vis))
        caps = "video/x-raw"
        if par is not None:
            caps += ",pixel-aspect-ratio=(fraction)%d/%d" % (par.numerator, par.denominator)
        try:
            f["par"].set_property("caps", Gst.Caps.from_string(caps))
            crop = f["crop"]
            # videocrop renegotiates on each set; that also re-sends the caps
            # through capssetter with the new aspect
            if quiet:
                for k, v in (("left", l), ("right", r), ("top", t), ("bottom", b)):
                    if crop.get_property(k) != v:
                        crop.set_property(k, v)
            else:
                for k, v in (("left", l), ("right", r), ("top", t), ("bottom", b)):
                    crop.set_property(k, v)
            GstVideo.VideoOverlay.set_render_rectangle(f["sink"], *vis)
            if not quiet:
                GstVideo.VideoOverlay.expose(f["sink"])
        except Exception as e:  # noqa
            self.log("geometry: %s" % e)

    def stop(self):
        """Blank the screen and play nothing (releases the DRM plane)."""
        with self._lock:
            self._cancel_image_timer()
            self._stop_video()
            self._stop_image()
            self._cur_path = None
            self._cur_kind = None
            self._active_bus = None

    # ---- transport / properties ------------------------------------------
    def toggle_pause(self):
        with self._lock:
            if self._cur_kind in ("image", "blank", "splash") or self.playbin is None:
                return  # a frozen image / black screen has nothing to pause
            self._paused = not self._paused
            self.playbin.set_state(
                Gst.State.PAUSED if self._paused else Gst.State.PLAYING)

    def get_pause(self):
        return self._paused

    def set_volume(self, vol):
        try:
            vol = max(0, min(100, float(vol)))
        except (TypeError, ValueError):
            return
        self._volume = vol
        if self.playbin is not None:
            self.playbin.set_property("volume", vol / 100.0)

    def get_volume(self):
        return self._volume

    def get_time_pos(self):
        return self._query(Gst.Format.TIME, "position")

    def get_duration(self):
        return self._query(Gst.Format.TIME, "duration")

    def _query(self, fmt, what):
        pb = self.playbin
        if pb is None or self._cur_kind == "image":
            return None
        try:
            if what == "position":
                ok, val = pb.query_position(fmt)
            else:
                ok, val = pb.query_duration(fmt)
        except Exception:
            return None
        if not ok or val < 0:
            return None
        return val / Gst.SECOND

    def set_audio_device(self, name):
        """Select the ALSA output device. 'auto'/blank → playbin default.
        Stored now; takes effect on the next pipeline (re)build (see restart)."""
        if not name or name == "auto":
            self._audio_device = None
        elif name.startswith("alsa/"):     # tolerate legacy mpv-style values
            self._audio_device = name[len("alsa/"):]
        else:
            self._audio_device = name
        self.log("audio device set to %s" % (self._audio_device or "default"))

    def set_av_delay(self, ms):
        """Set the live-stream audio delay (ms) used to match A/V under
        sync=false. Applies live if a stream is currently playing."""
        try:
            ms = max(0, min(2000, int(ms)))
        except (TypeError, ValueError):
            return
        self._av_delay_ms = ms
        if self._cur_kind == "stream" and self._adelay is not None:
            self._adelay.set_property("min-threshold-time", ms * Gst.MSECOND)
        self.log("stream A/V delay set to %d ms" % ms)

    # DRM/raw fourcc -> GStreamer raw format, for packed 4:2:0 frames we can
    # re-wrap and JPEG-encode cheaply
    _PACKED_420 = {"YU12": "I420", "YV12": "YV12", "NV12": "NV12", "NV21": "NV21"}

    def screenshot(self, path):
        """Refresh the live HDMI preview at `path`. Single-flight + background so
        snapshots never pile up and starve the audio thread. Cheap path: grab the
        frame playbin already decoded (no URL re-decode / AES / network). Falls
        back to a one-frame ffmpeg decode for images or odd pixel layouts."""
        if not self._shot_lock.acquire(blocking=False):
            return False                      # one already in flight; skip

        def run():
            try:
                if not self._grab_from_pipeline(path):
                    self._grab_with_ffmpeg(path)
            finally:
                self._shot_lock.release()
        threading.Thread(target=run, daemon=True).start()
        return True

    def _grab_from_pipeline(self, path):
        """Tap playbin's last decoded frame and JPEG-encode it. Returns False
        (so the caller can fall back) if there's no usable frame."""
        pb = self.playbin
        if pb is None or self._cur_kind == "image":
            return False
        try:
            sample = pb.get_property("sample")
        except Exception:
            sample = None
        if sample is None:
            return False
        st = sample.get_caps().get_structure(0)
        ok_w, w = st.get_int("width")
        ok_h, h = st.get_int("height")
        fmt = self._PACKED_420.get(st.get_string("drm-format") or "")
        if fmt is None:                       # plain system-memory raw?
            f2 = st.get_string("format")
            fmt = f2 if f2 in self._PACKED_420.values() else None
        if not (ok_w and ok_h and fmt):
            return False
        buf = sample.get_buffer()
        ok, mi = buf.map(Gst.MapFlags.READ)
        if not ok:
            return False
        try:
            if mi.size != w * h * 3 // 2:     # not tightly packed -> bail
                return False
            data = bytes(mi.data)
        finally:
            buf.unmap(mi)
        unflip = "rotate-180" if self._pb_rot == 180 else None   # as on screen
        tw = 640
        th = max(2, int(round(tw * h / w)) & ~1)
        desc = ("appsrc name=src format=time "
                "caps=video/x-raw,format=%s,width=%d,height=%d,framerate=25/1 "
                "! videoconvert %s! videoscale ! video/x-raw,width=%d,height=%d "
                "! jpegenc quality=70 ! appsink name=out max-buffers=1"
                % (fmt, w, h, ("! videoflip method=%s " % unflip) if unflip else "",
                   tw, th))
        try:
            conv = Gst.parse_launch(desc)
        except Exception:
            return False
        try:
            src = conv.get_by_name("src")
            out = conv.get_by_name("out")
            conv.set_state(Gst.State.PLAYING)
            src.emit("push-buffer", Gst.Buffer.new_wrapped(data))
            src.emit("end-of-stream")
            s = out.emit("try-pull-sample", 4 * Gst.SECOND)
            if not s:
                return False
            b = s.get_buffer()
            ok, mi = b.map(Gst.MapFlags.READ)
            if not ok:
                return False
            try:
                jpg = bytes(mi.data)
            finally:
                b.unmap(mi)
            tmp = path + ".tmp.jpg"
            with open(tmp, "wb") as f:
                f.write(jpg)
            os.replace(tmp, path)
            return True
        except Exception:
            return False
        finally:
            conv.set_state(Gst.State.NULL)

    def _grab_with_ffmpeg(self, path):
        """Fallback: decode one frame from the source with ffmpeg (one thread)."""
        with self._lock:
            src = self._cur_path
            kind = self._cur_kind
        is_url = bool(src) and src.startswith(("http://", "https://"))
        if not src or (not is_url and not os.path.exists(src)):
            return False
        pos = self.get_time_pos()
        if pos is None:
            pos = self._cur_start
        cmd = ["ffmpeg", "-y", "-nostdin", "-threads", "1"]
        if kind not in ("image", "stream") and not is_url:
            cmd += ["-ss", "%.3f" % max(0.0, pos)]
        tmp = path + ".tmp.jpg"
        turn = {90: "transpose=1,", 180: "hflip,vflip,", 270: "transpose=2,"}.get(
            self._rot, "")                    # source file -> as on screen
        cmd += ["-i", src, "-frames:v", "1", "-q:v", "3",
                "-vf", turn + "scale=640:-2", tmp]
        try:
            subprocess.run(cmd, capture_output=True, timeout=15)
            if os.path.exists(tmp):
                os.replace(tmp, path)
                return True
        except Exception:
            pass
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        return False

    # ---- bus watching -----------------------------------------------------
    def _watch_bus(self):
        while not self._stop:
            bus = self._active_bus
            if bus is None:
                time.sleep(0.1)
                continue
            msg = bus.timed_pop_filtered(
                100 * Gst.MSECOND,
                Gst.MessageType.EOS | Gst.MessageType.ERROR)
            if msg is None:
                continue
            if msg.type == Gst.MessageType.EOS:
                self._emit({"event": "end-file", "reason": "eof"})
            elif msg.type == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                self.log("gst error: %s (%s)" % (err, dbg))
                self._vid_loaded = None      # broken pipeline: reload, don't seek
                self._emit({"event": "end-file", "reason": "error"})

    def _emit(self, ev):
        for h in list(self.event_handlers):
            try:
                h(ev)
            except Exception as e:  # noqa
                self.log("event handler error: %s" % e)


class PlayerEngine:
    """Drives playback of playlist items through GstPlayer with per-item options."""

    def __init__(self, player, log=print):
        self.player = player
        self.log = log
        self.lock = threading.RLock()
        self.items = []           # resolved item dicts currently playing
        self.index = 0
        self.loop_playlist = False
        self.loops_left = 0       # remaining loops for current item
        self.current = None       # the item dict now playing
        self.playlist_id = None   # id of the playlist being played, if any
        self.playlist_name = None
        self.playing_default = False
        self.blanked = False      # screen forced black; any new play clears it
        self._gen = 0             # generation counter to cancel stale timers
        player.event_handlers.append(self._on_event)

    # ---- public API -------------------------------------------------------
    def play_playlist(self, playlist):
        with self.lock:
            items = [self._resolve(i) for i in playlist.get("items", [])]
            items = [i for i in items if i]
            if not items:
                self.log("playlist empty: %s" % playlist.get("name"))
                self.play_default()
                return
            self.items = items
            self.index = 0
            self.loop_playlist = bool(playlist.get("loop_playlist", True))
            self.playlist_name = playlist.get("name")
            self.playlist_id = playlist.get("id")
            self.playing_default = False
            self._load_current()

    def reapply(self):
        """Resume playback after a player restart."""
        with self.lock:
            if self.items and not self.playing_default:
                self._load_current()
            else:
                self.play_default()

    def play_default(self):
        with self.lock:
            cfg = config.load()
            item = cfg["settings"].get("default_item")
            self.items = []
            self.playlist_name = None
            self.playlist_id = None
            self.current = None
            self.blanked = False
            if not item:
                self.playing_default = True
                self._bump_gen()
                self.player.stop()
                return
            ritem = self._resolve(item)
            if not ritem:
                self.playing_default = True
                self.player.stop()
                return
            self.playing_default = True
            self._play_item(ritem)

    def stop(self):
        """Stop the active playlist and fall back to the default item."""
        self.play_default()

    def blank(self):
        """Black out the screen. The current playlist/position is remembered so
        unblank() resumes it; any new play (manual or scheduled) also unblanks."""
        with self.lock:
            self._bump_gen()          # cancel fades / retries of the current item
            self.blanked = True
            self.player.blank()

    def unblank(self):
        with self.lock:
            if not self.blanked:
                return
            self.blanked = False
            self.reapply()

    def status(self):
        with self.lock:
            cur = self.current
        return {
            "playing": cur is not None,
            "playing_default": self.playing_default,
            "blanked": self.blanked,
            "geometry_own": bool(cur and cur.get("geometry")),
            "playlist_name": self.playlist_name,
            "index": self.index,
            "count": len(self.items),
            "current": {
                "file": cur.get("file") or cur.get("name"),
                "type": cur.get("type"),
            } if cur else None,
            "time_pos": self.player.get_time_pos(),
            "duration": self.player.get_duration(),
            "volume": self.player.get_volume(),
            "paused": bool(self.player.get_pause()),
        }

    # ---- internals --------------------------------------------------------
    def _resolve(self, item):
        if item.get("type") == "stream":
            r = dict(item)
            r["_type"] = "stream"
            r["_abs"] = None
            return r
        try:
            ap = media.abs_path(item["file"])
        except Exception:
            return None
        if not os.path.exists(ap):
            self.log("missing file: %s" % item.get("file"))
            return None
        info = media.probe(item["file"])
        r = dict(item)
        r["_abs"] = ap
        r["_type"] = item.get("type") or media.media_type(item["file"])
        r["_duration"] = info.get("duration")
        r["_has_audio"] = info.get("has_audio")
        r["_codec"] = info.get("codec")
        return r

    def _bump_gen(self):
        self._gen += 1
        return self._gen

    def _resolve_stream(self, item):
        if item.get("provider") == "nrk":
            return nrk.resolve(item.get("channel"))
        return item.get("url")

    def _retry_current(self, gen):
        """Re-attempt the current item after a delay (e.g. a live stream that
        was momentarily unreachable), unless playback has moved on."""
        def go():
            with self.lock:
                if gen == self._gen and self.current:
                    self._play_item(self.current)
        t = threading.Timer(5, go)
        t.daemon = True
        t.start()

    def _load_current(self):
        if not self.items:
            self.play_default()
            return
        if self.index >= len(self.items):
            if self.loop_playlist:
                self.index = 0
            else:
                self.play_default()
                return
        item = self.items[self.index]
        loop = item.get("loop", 1)
        # "always"/0/None => infinite (sentinel -1); otherwise N total plays
        if loop in (0, "always", None):
            self.loops_left = -1
        else:
            self.loops_left = max(1, int(loop))
        self._play_item(item)

    def screen_geometry(self):
        return clean_geometry(config.load()["settings"].get("geometry"))

    def _play_item(self, item):
        self.current = item
        self.blanked = False
        # a playlist item may carry its own picture geometry; else the screen's
        self.player.use_geometry(item.get("geometry") or self.screen_geometry())
        gen = self._bump_gen()
        t = item["_type"]
        eff_len = None
        if t == "image":
            dur = float(item.get("duration") or 10)
            self.player.load(item["_abs"], kind="image", hold=dur)
            eff_len = dur
        elif t == "stream":
            url = self._resolve_stream(item)
            hold = float(item.get("duration") or 0) or None
            if not url:
                self.log("stream unavailable: %s; retrying"
                         % (item.get("name") or item.get("channel")))
                self._retry_current(gen)
                return
            self.player.load(url, kind="stream", hold=hold,
                             subtitles=bool(item.get("subtitles")))
            eff_len = hold
        else:
            tin = float(item.get("in") or 0)
            tout = item.get("out")
            end = None
            if tout not in (None, "", 0):
                end = float(tout)
                eff_len = end - tin
            elif item.get("_duration"):
                eff_len = float(item["_duration"]) - tin
            self.player.load(item["_abs"], kind=t, start=tin, end=end)
        # volume + fades (videos with audio only)
        vol = int(item.get("volume", 100)) if t != "image" else 100
        fade_in = float(item.get("fade_in") or 0) if t != "image" else 0
        fade_out = float(item.get("fade_out") or 0) if t != "image" else 0
        if fade_in > 0:
            self.player.set_volume(0)
            self._start_fade(gen, 0, vol, fade_in, delay=0)
        else:
            self.player.set_volume(vol)
        if fade_out > 0 and eff_len and eff_len > fade_out:
            self._start_fade(gen, vol, 0, fade_out, delay=eff_len - fade_out)

    def _start_fade(self, gen, frm, to, dur, delay):
        def run():
            if delay:
                time.sleep(delay)
            if gen != self._gen:
                return
            steps = max(1, int(dur * 15))
            for s in range(1, steps + 1):
                if gen != self._gen:
                    return
                v = frm + (to - frm) * (s / steps)
                self.player.set_volume(round(v, 1))
                time.sleep(dur / steps)
        threading.Thread(target=run, daemon=True).start()

    def _on_event(self, ev):
        if ev.get("event") != "end-file":
            return
        if ev.get("reason") not in ("eof", "error"):
            return  # stop/quit handled elsewhere or manual
        with self.lock:
            if self.playing_default:
                if self.current:        # default item loops forever
                    self._play_item(self.current)
                return
            if not self.items:
                return
            if self.loops_left == -1:   # infinite loop on this item
                self._play_item(self.current)
                return
            if self.loops_left > 1:     # more plays of this item remain
                self.loops_left -= 1
                self._play_item(self.current)
                return
            self.index += 1             # advance to next item
            self._load_current()


# module-level singletons, wired in __init__
player = None
engine = None
