#!/usr/bin/env python3
"""Offline test for the normalizer's runtime probe (fix 89: the fallback chain).

probe_vdur() answers one question: how long is the FILM stream? fix 61 made
that question be asked of the *primary video stream* (never the container),
because a longer dub or a cover-art still inflates the container duration.

fix 89 adds the case that broke a real title: some HEVC MKVs carry NO
per-stream duration at all (Natural Born Killers, 2026-12-01 — duration=N/A,
nb_frames=N/A, avg_frame_rate=24/1, container 7315.875 s), so the normalizer
logged `skip(no duration)` every 10 minutes and never remuxed the film. The
chain is now:

    1. the stream duration, else the MKV DURATION tag   (fix 61)
    2. PACKET COUNT / frame rate                         (fix 89, accurate)
    3. format=duration                                   (fix 89, LAST resort)

The probe functions are extracted from phase5_apply.sh and run against a MOCK
docker that answers with canned ffprobe output, so the test proves the real
code paths (including the ffprobe flags) without a container, a VM or network.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

APPLY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "..", "phase5_apply.sh")

fails = 0


def check(label, cond, detail=""):
    global fails
    print("  %s  %s %s" % ("PASS" if cond else "FAIL", label, "" if cond else detail))
    if not cond:
        fails += 1


def heredoc_body():
    src = open(APPLY).read()
    m = re.search(r"cat >/usr/local/sbin/media-normalize <<'MEDNORMEOF'\n(.*?)\nMEDNORMEOF\n",
                  src, re.S)
    if not m:
        sys.exit("could not extract the media-normalize heredoc from phase5_apply.sh")
    return m.group(1)


def probe_funcs():
    """probe(), probe_vdur(), pkt_dur(), probe_pkt_dur(), probe_fmt_dur()."""
    body = heredoc_body()
    i = body.find("probe() {")
    j = body.find("# decide: original-language audio")
    if i < 0 or j < 0 or j < i:
        sys.exit("could not locate the probe functions in the heredoc")
    return body[i:j]


HARNESS = r'''#!/usr/bin/env bash
# mock the containerised ffprobe: the normalizer calls `docker run ... ffprobe`
set -uo pipefail
RE_IMG="jellyfin/jellyfin:12.4"
FFPROBE="/usr/lib/jellyfin-ffmpeg/ffprobe"
FFMPEG="/usr/lib/jellyfin-ffmpeg/ffmpeg"
LOG=/dev/null
STATE=/tmp
LOCK=/tmp/opencode-mock.lock

docker() {
    # the ffprobe arguments are everything after the image name
    local seen=0 rest=""
    for a in "$@"; do
        if [ "$seen" = "1" ]; then rest="$rest $a"; continue; fi
        if [ "$a" = "$RE_IMG" ]; then seen=1; fi
    done
    printf '%s\n' "$rest" >>"$MOCK_LOG"
    case "$rest" in
        *-count_packets*)
            case "$rest" in
                *"-select_streams v:0"*) cat "$MOCK_PKT_V0" ;;
                *)                        cat "$MOCK_PKT_ALL" ;;
            esac ;;
        *"format=duration"*) cat "$MOCK_FMT" ;;
        *)                  cat "$MOCK_STREAMS" ;;
    esac
    return 0
}

. "$FUNCS"
probe_vdur "$1"
'''


def run(streams, pkt_v0=None, pkt_all=None, fmt=None):
    """Run probe_vdur against canned ffprobe answers -> (seconds, calls)."""
    d = tempfile.mkdtemp(prefix="normvdur.")
    funcs = os.path.join(d, "funcs.sh")
    open(funcs, "w").write(probe_funcs())
    harness = os.path.join(d, "harness.sh")
    open(harness, "w").write(HARNESS)

    def put(name, content):
        p = os.path.join(d, name)
        if content is None:
            content = ""
        if not isinstance(content, str):
            content = json.dumps(content)
        open(p, "w").write(content)
        return p

    env = dict(os.environ,
               FUNCS=funcs,
               MOCK_STREAMS=put("streams.json", streams),
               MOCK_PKT_V0=put("pkt_v0.json", pkt_v0),
               MOCK_PKT_ALL=put("pkt_all.json", pkt_all),
               MOCK_FMT=put("fmt.txt", fmt),
               MOCK_LOG=os.path.join(d, "calls.log"))
    r = subprocess.run(["bash", harness, "/data/media/movies/Film (1994)/Film.mkv"],
                       capture_output=True, text=True, env=env)
    calls = open(env["MOCK_LOG"]).read() if os.path.exists(env["MOCK_LOG"]) else ""
    return r.stdout.strip(), calls, r.stderr


def stream(idx, kind="video", codec="hevc", w=1920, h=1038, br=0, dur=None,
           afr=None, rfr=None, tags=None, disp=None):
    s = {"index": idx, "codec_type": kind, "codec_name": codec,
         "width": w, "height": h, "bit_rate": br}
    if dur is not None:
        s["duration"] = dur
    if afr is not None:
        s["avg_frame_rate"] = afr
    if rfr is not None:
        s["r_frame_rate"] = rfr
    if tags:
        s["tags"] = tags
    if disp:
        s["disposition"] = disp
    return s


NBK = "/data/media/movies/Natural Born Killers (1994)/Natural Born Killers (1994) Bluray-1080p Proper.mkv"

print("== 1. the stream has a duration: it is used, and nothing else is asked ==")
out, calls, err = run({"streams": [stream(0, dur="7315.875000", afr="24/1")]})
check("the film runtime is 7315 s", out == "7315", "%r %s" % (out, err))
check("no packet counting was needed", "-count_packets" not in calls, calls)
check("no container duration was needed", "format=duration" not in calls, calls)

print("\n== 2. no stream duration, but the MKV DURATION tag is there (fix 61) ==")
out, calls, err = run({"streams": [stream(0, dur="N/A", afr="24/1",
                                          tags={"DURATION": "02:01:55.758"})]})
check("the tag is used", out == "7315", "%r %s" % (out, err))
check("still no packet counting", "-count_packets" not in calls, calls)

print("\n== 3. NO per-stream duration: the packet count is the fallback ==")
out, calls, err = run({"streams": [stream(0, dur="N/A", afr="24/1")]},
                       pkt_v0={"streams": [{"nb_read_packets": "175581",
                                            "avg_frame_rate": "24/1"}]})
check("175581 packets at 24/1 = 7315 s", out == "7315", "%r %s" % (out, err))
check("the packets were counted with -count_packets", "-count_packets" in calls, calls)
check("the first video stream was selected (v:0)", "-select_streams v:0" in calls, calls)
check("nb_read_packets and avg_frame_rate were requested",
      "nb_read_packets" in calls and "avg_frame_rate" in calls, calls)
check("the container duration was NOT used", "format=duration" not in calls, calls)

print("\n== 4. the packet count is N/A: the container duration is the last resort ==")
out, calls, err = run({"streams": [stream(0, dur="N/A", afr="24/1")]},
                       pkt_v0={"streams": [{"nb_read_packets": "N/A",
                                            "avg_frame_rate": "24/1"}]},
                       fmt="7315.875000\n")
check("the container duration is used", out == "7315", "%r %s" % (out, err))
check("the packet count was tried first", "-count_packets" in calls, calls)
check("the container duration was the LAST call",
      "format=duration" in calls
      and calls.index("-count_packets") < calls.index("format=duration"), calls)

print("\n== 5. nothing is measurable: fail closed (empty -> skip(no duration)) ==")
out, calls, err = run({"streams": [stream(0, dur="N/A", afr="24/1")]},
                       pkt_v0={"streams": [{"nb_read_packets": "N/A",
                                            "avg_frame_rate": "24/1"}]},
                       fmt="N/A\n")
check("no duration is returned", out == "", "%r %s" % (out, err))
check("both fallbacks were tried", "-count_packets" in calls and "format=duration" in calls,
      calls)

print("\n== 6. a zero frame rate is not a division by zero ==")
out, calls, err = run({"streams": [stream(0, dur="N/A", afr="0/0")]},
                       pkt_v0={"streams": [{"nb_read_packets": "175581",
                                            "avg_frame_rate": "0/0"}]},
                       fmt="7315.875000\n")
check("a 0/0 rate falls through to the container duration", out == "7315",
      "%r %s" % (out, err))

print("\n== 7. avg_frame_rate unusable but r_frame_rate known ==")
out, calls, err = run({"streams": [stream(0, dur="N/A", afr="0/0", rfr="24/1")]},
                       pkt_v0={"streams": [{"nb_read_packets": "175581",
                                            "avg_frame_rate": "0/0"}]},
                       fmt="7315.875000\n")
check("the nominal rate is the last measured fallback", out == "7315",
      "%r %s" % (out, err))

print("\n== 8. cover art FIRST: the count must come from the FILM, not v:0 ==")
streams = {"streams": [stream(0, codec="mjpeg", w=600, h=600, dur="N/A", afr="25/1"),
                        stream(1, dur="N/A", afr="24/1")]}
out, calls, err = run(streams,
                       pkt_v0={"streams": [{"nb_read_packets": "1", "avg_frame_rate": "25/1"}]},
                       pkt_all={"streams": [{"index": 0, "nb_read_packets": "1",
                                             "avg_frame_rate": "25/1"},
                                            {"index": 1, "nb_read_packets": "175581",
                                             "avg_frame_rate": "24/1"}]},
                       fmt="7315.875000\n")
check("the FILM stream is measured, not the still", out == "7315", "%r %s" % (out, err))
check("the still was not counted (v:0 was not used)", "-select_streams v:0" not in calls,
      calls)
check("every video stream was counted and the film picked by index",
      "-select_streams v " in calls, calls)

print("\n== 9. no video stream at all: nothing to measure ==")
out, calls, err = run({"streams": [stream(0, kind="audio", codec="ac3")]},
                       pkt_v0={"streams": [{"nb_read_packets": "1", "avg_frame_rate": "1/1"}]},
                       fmt="100.000000\n")
check("no duration is returned", out == "", "%r %s" % (out, err))

print("\n== 10. the verify gate is still +-5 s (fix 61/89) ==")
src = open(APPLY).read()
check("d2 must not be shorter than d1 - 5", '[ "$d2" -ge $((d1 - 5)) ]' in src)
check("d2 must not be longer than d1 + 5", '[ "$d2" -le $((d1 + 5)) ]' in src)
check("both durations come from probe_vdur",
      'd1=$(probe_vdur "$f")' in src and 'd2=$(probe_vdur "$tmp")' in src)
check("the skip is still fail-closed", "skip(no duration)" in src)

print("\n%s" % ("ALL PASS" if not fails else "%d FAILED" % fails))
sys.exit(1 if fails else 0)
