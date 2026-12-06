# SSVv2 format and decoder boundary

ScreenSafe 0.6.0 integrates this path into Videos, thumbnails and live preview. It remains separate from prepared procedural playback and has not received marketplace approval. Bare renderer invocation still requires the trusted wrapper to read compressed files. Pack authors provide data, not commands or native code.

The format keeps **16-bit frame references**. It permits up to **65,535 frames**, fixed **24 FPS**, even dimensions up to **1280 × 720**, and **512 MiB per file**. That is at most **45 minutes 30.625 seconds**, subject to storage and conversion budgets. JPEG SSV v1 keeps its existing five-minute, 7,200-frame limits. No renderer frame identifiers were widened.

## Import and explicit CLI playback

The normal installation includes the renderer and helpers. Maintainers can rebuild the renderer with `scripts/build-release`. On a standard Omarchy system the remaining tools and libraries are already supplied by the base installation; there is no additional installer or runtime download. This path uses the existing bundled resource launcher and sandbox, and system FFmpeg. H.264 encoding needs FFmpeg's libx264; AV1 encoding uses libaom and decoding uses libdav1d. Missing support fails the operation rather than installing anything.

```sh
python3 tools/videos/ssv2.py SOURCE.mp4 /tmp/ssv2-clips/clip.ssv --codec h264
# Alternatively: --codec av1

python3 tools/videos/play_v2.py --renderer "$PWD/bin/screensafe-$(uname -m)" -- \
  run --pack "$PWD/packs/videos" --videos /tmp/ssv2-clips
```

The wrapper supports `render`, `check`, `thumbnail`, `catalog` and `preview`. Preview retains a separate inherited text-input pipe before confinement; decoder packets keep their private stdin socket. Only a bounded pipe or regular control file is accepted, with no unsafe raw-FD construction or named listener. The default delivery streams pixels into renderer-owned buffers; `--delivery snapshot` selects sealed snapshots. Hardware startup first admits a complete snapshot so unavailable hardware cannot return a misleading stream. Direct CLI use changes no preferences. Marketplace verification applies only to the exact listed commit. SSVv2 remains a ScreenSafe-specific envelope, not a general interchange standard.

## Explicit H.264 hardware profile

The default wrapper profile is software decoding. Hardware H.264 is an explicit, default-off profile for PCI VAAPI render nodes:

```sh
python3 tools/videos/play_v2.py --decoder vaapi --device /dev/dri/renderD128 \
  --renderer "$PWD/bin/screensafe-$(uname -m)" -- \
  check "$PWD/packs/videos" --videos /tmp/ssv2-clips --size 640x360 --seconds 5
```

The caller selects the device; packs and decoder requests cannot supply one. FFmpeg downloads VAAPI frames as NV12 on the decoder thread while the decode context is live. The filter requires NV12 before scaling to RGBA and disables automatic format conversion, so the native H.264 software decoder's planar YUV output is refused. Unavailable hardware, unsupported profiles and AV1 files are refused. Select `--decoder software` explicitly when needed. Decoder profile/level mismatch and unsafe-output overrides are disabled. FFmpeg's allocation and decoded-pixel limits apply alongside the process caps, so a small SSV header cannot authorize an oversized coded picture.

The broker retains the render-node identity and verifies it again inside the cage before codec startup. Symlinks, primary/card nodes and non-render devices are refused. The worker receives one render node and eight pinned read-only metadata files with the sysfs links needed by the driver. It receives no whole `/sys`, PCI resource/config/ROM files, other GPU devices or display socket. The parent-only device handle is not inherited, and setup descriptors are consumed before codec execution. New sockets and connections are denied by seccomp independently of network namespaces; normal threads remain available.

This preserves final CPU composition and runtime guarding. No DMA-BUF or GPU-writable image is admitted to the renderer. Both direct delivery and sealed snapshots finish copying pixels before checking or displaying them. Render nodes exclude modesetting/DRM-master authority, but expose rendering ioctls and the kernel/driver attack surface; see the [kernel DRM documentation](https://docs.kernel.org/gpu/drm-uapi.html#render-nodes). CPU/address-space limits do not establish a global GPU-memory quota, guarantee recovery from a kernel/driver hang, or make arbitrary GPU ioctls harmless. This is part of the 0.6.0 review surface, separately from the software default.

Physical-GPU tests are opt-in: set `SCREENSAFE_TEST_RENDER_NODE` to an explicit accessible render node when running the importer/playback suite. Ordinary CI runs the software cage, protocol and failure tests and skips physical-GPU cases. Actual laptop tests cover hardware-required composition in all six styles, flash rejection, seeks, neighbors, loops, immutable delivery and parent-death cleanup. These are functional/security checks, not a new power or endurance result. Native ARM display/hardware qualification and other hardware APIs remain open.

## Encode and validate

The importer accepts a retained, no-follow regular-file descriptor of at most 2 GiB for MP4, MOV, M4V, AVI, MKV or WebM. It forces the same demuxer for metadata and encoding and excludes cover art when selecting the video track. It normalizes one video stream to fixed 8-bit YUV420, dimensions and cadence, with no audio, subtitles or variable resolution. HDR transfer functions are refused. The profiles use closed one-second GOPs without frame reordering. H.264 uses CRF 16.8 (chosen so a 47-second grain-heavy 720p clip stays under 50 MB; 16.0 measured 51.9 MiB at SSIM 0.980, 16.8 measured 46.9 MiB at 0.979 with slightly lower decode CPU), x264's `fastdecode` tuning, and disabled B-frames and scene-cut keyframes. The tuning disables CABAC, deblocking and weighted prediction to reduce software decode work; see the [x264 implementation](https://github.com/mirror/x264/blob/master/common/base.c). AV1 uses libaom CRF 24, no lag/alternate-reference frames, and fixed keyframe spacing. These are ScreenSafe import profiles, not a claim of equivalent quality between codecs.

Encoder jobs cover 30 seconds for H.264 and 4 seconds for AV1. A confined full decode of each job checks actual dimensions, pixel format, frame count and keyframe spacing. Jobs retain the existing 180 CPU-second, 2 GiB address-space, 64-descriptor, 128 MiB regular-file and 64 MiB scratch limits. Encoder/validation wall deadlines are at most 90 seconds each, with a 30-minute overall codec-pipeline budget. Complexity can exhaust a budget before reaching the format ceiling; no partial archive is published.

The parent streams output into private temporary files. Assembly temporarily needs up to twice the compressed file size, plus a bounded index. Publication never replaces an existing destination, including a racing symlink. Cancellation, changed input or failed profile checks remove staging. No video bytes are downloaded.

## File layout

All integer fields are little-endian. The 64-byte header is `8s, 14×u32`:

| Field | Value |
|---|---|
| magic | `SSVID002` |
| width, height | Even, 2..1280 and 2..720 |
| fps, frames | 24; 1..65,535 |
| codec | 2: H.264 Annex B; 1: AV1 length-delimited OBU temporal units |
| GOP | 24 |
| flags | 1: fixed profile without reordering |
| config length | 0 |
| six reserved words | All zero |

The header is followed by one 16-byte `(offset:u64, length:u32, flags:u32)` record per frame, then contiguous payload. Bit 0 marks each multiple of 24 as a GOP start; all other bits are zero. Each access unit is 1 byte..2 MiB. The first starts exactly after the index; holes, overlaps, overflow, extra data and out-of-file ranges are refused. The renderer parses this bounded envelope, never codec syntax or general media containers. Import-side splitting recognizes only Annex B/AUD framing or bounded OBU length fields. Declared index flags are not a security credential or proof of arbitrary bitstream behavior.

## Runtime boundary

A trusted Python broker starts the renderer with a private `SOCK_SEQPACKET` stdin channel. The renderer duplicates it before confinement, then retains the same filesystem/network/process restrictions as ordinary playback. A request carries one retained read-only input descriptor, a sequence number and a bounded frame index. It cannot choose a command, path, filter or decoder option.

The development wrapper permits up to two recoveries in a rolling five-second window in hardware/direct-stream mode. A validated private pixel stream ending early can request the same frame once. Malformed metadata, wrong descriptor types, timeouts and software mode cannot. The fourth request word is normally zero. For recovery it is `0x80000000 | remaining_milliseconds`, with 1–5,000 ms and every other encoding rejected. The broker independently checks its rolling window and requires the immediately preceding direct-stream reply to have the same retained-file identity and frame. It closes the old decoder and cache, confirms the previous worker has exited, and starts a fresh cage under the same pinned hardware authority. The renderer validates the complete sealed snapshot before caching, composition and flash guarding. Both exchanges share one five-second end-to-end frame deadline, including the decoder restart. Normal bounded cleanup remains separate. A failed retry or a third eligible failure in the window retains the cause and selects live fallback. Each attempt and outcome is logged with its timestamp as playback runs.

The broker independently validates the index and uses one active decoder in the existing user/mount/PID/network namespace cage. It receives no home or compositor socket; software mode receives no GPU node, while the explicit VAAPI profile has the authority described above. FFmpeg has fixed decoder/demuxer arguments, thread-only process creation, bounded stderr and pipe backpressure. A cold seek decodes at most one GOP; a sequential request normally decodes one new frame. Each request has a five-second decode budget. The decoder is recycled before its normal cumulative CPU usage reaches the hard limit, so long playback does not depend on an unbounded process budget.

The default delivery transfers a private Unix stream descriptor and Rust reads exactly one bounded frame into owned memory under a total five-second deadline. This avoids routing every frame through Python byte buffers and a new memfd. Rust rejects other socket families/types and checks response identity, descriptor count, dimensions and byte length. Twelve raw frames are cached in Rust for neighbor access and crop/tone variants; returned images are separately owned. An internal clip identity prevents cache confusion when descriptors are reused; frame references remain 16-bit.

Skipped neighboring frames can use a bounded sealed-memfd cache in the broker, and `--delivery snapshot` uses that transport for every frame. Rust verifies all write/grow/shrink/seal locks and exact size before reading a snapshot. Both transports finish the owned copy before compositing or guarding. No worker-writable buffer can change the image after admission. Working sets are bounded independently of clip length; codec reference buffers are separate and resource-limited.

The ordinary rasterizer applies crop, tone, curvature, device/Film art and optional overlay. The existing runtime flash guard remains after final composition. This path does **not** use the procedural cache's offline GPU approval or assume that a media hash constrains decoder output. A compromised codec still has its confined syscall/kernel surface; isolation is not a promise that bugs are impossible.

There is no idle broker polling timer: renderer EOF and the parent's pidfd end the work. Codec death, invalid metadata, incomplete frames, expired deadlines or input mutation refuse the video. A well-formed refusal allows subsequent clips; a broken transport closes the playback session. Shutdown cleans up the decoder and renderer.

## Evidence and remaining qualification

Tests cover v1 compatibility, the 16-bit ceiling, malformed indexes, byte-wise stream framing, encoder job/GOP boundaries, a clip longer than five minutes, immutable snapshots, direct/snapshot pixel equality, stream ownership/deadlines, full neighbor/loop access, all six device styles, actual composed-frame flash rejection, and parent-death cleanup.

Local laptop trials of a 47-second, grain-heavy 720p clip found a storage/runtime tradeoff. JPEG v1 occupied 125.1 MiB; tuned H.264 occupied 51.8 MiB and AV1 32.0 MiB. On the same renderer binary, short full-screen trials used about 30% of one CPU core for JPEG, 45–46% for tuned H.264 and 63% for AV1. Direct delivery reduced CPU work compared with the sealed-snapshot prototype; the H.264 tuning reduced it further. Neither compressed path beat the current JPEG runtime on this input. Sampled luma quality against the provided MP4 was higher than v1 for both codecs; these are single-clip observations, not codec-wide quality guarantees.

The tested device styles and loop transitions completed without broker failures. Observed client submissions stayed near 24/s without gaps over 100 ms, which does not establish physical presentation timing or guarantee that every submission contains a fresh video frame. These short trials do not establish thermal endurance.

Earlier laptop power tests found guarded software H.264 delivery used less package power than hardware decode with CPU readback in that pipeline. Later owned-pixel work also reduced JPEG cost, so those results are not a fresh comparison of this combined implementation. AV1 has no corresponding watt measurement. New imports default to H.264 for storage, duration and the hardware target; JPEG remains an explicit compatibility option. Hardware selection stays opt-in pending broader power/security qualification. File size, CPU, image quality and watts are distinct measurements; no new battery-runtime percentage is claimed.

Remaining qualification includes more laptop endurance trials, physical ARM playback, other GPUs and more representative clips. The trusted broker and codec-at-playback surface are included in the 0.6.0 review; hardware selection remains explicit and default-off. Future envelope/profile changes require versioned compatibility and fresh validation. GitHub attestations cover the committed application executables; they do not certify codec correctness, encoded-media quality or battery savings.
