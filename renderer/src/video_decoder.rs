//! Optional prototype-only decoder channel. No codec code or new process
//! authority in the renderer. Bounded RGBA delivery becomes owned memory before
//! entering the ordinary compositor and its runtime flash guard.
use std::collections::VecDeque;
use std::fs::File;
use std::io::{Read, Write};
use std::mem::MaybeUninit;
use std::os::fd::AsFd;
use std::os::unix::fs::{FileExt, FileTypeExt, OpenOptionsExt};
use std::os::unix::net::UnixStream;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const MAGIC: u32 = 0x32565353;
// A recovery request retains the same input descriptor/frame and carries only
// its remaining time budget. All other previously-reserved values stay invalid.
const RECOVERY: u32 = 0x8000_0000;
const RECOVERY_WINDOW: Duration = Duration::from_secs(5);
const RECOVERY_LIMIT: usize = 2;
static CLIENT: OnceLock<Mutex<Client>> = OnceLock::new();
static CONTROL_INPUT: OnceLock<File> = OnceLock::new();

fn inherited_control_input(number: u32) -> Result<File, String> {
    if !(3..=1023).contains(&number) {
        return Err("invalid control input descriptor".into());
    }
    // Reopening a pipe through procfs is safe Rust and keeps the decoder's
    // private stdin socket separate from the panel's bounded text controls.
    let path = format!("/proc/self/fd/{number}");
    let kind = std::fs::metadata(&path).map_err(|e| e.to_string())?.file_type();
    if !kind.is_fifo() && !kind.is_file() {
        return Err("control input must be a pipe or regular file".into());
    }
    let input = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_CLOEXEC)
        .open(path)
        .map_err(|e| format!("can't retain control input: {e}"))?;
    let kind = input.metadata().map_err(|e| e.to_string())?.file_type();
    if !kind.is_fifo() && !kind.is_file() {
        return Err("control input must be a pipe or regular file".into());
    }
    Ok(input)
}

pub fn control_input() -> Result<File, String> {
    match CONTROL_INPUT.get() {
        Some(input) => input.try_clone().map_err(|e| e.to_string()),
        None => std::io::stdin().as_fd().try_clone_to_owned().map(File::from).map_err(|e| e.to_string()),
    }
}

pub fn available() -> bool {
    CLIENT.get().is_some()
}

#[derive(Default)]
struct RecoveryWindow(VecDeque<Instant>);

impl RecoveryWindow {
    fn claim(&mut self, now: Instant) -> bool {
        while self.0.front().is_some_and(|at| now.duration_since(*at) >= RECOVERY_WINDOW) {
            self.0.pop_front();
        }
        if self.0.len() == RECOVERY_LIMIT {
            return false;
        }
        self.0.push_back(now);
        true
    }
}

fn recovery_event(phase: &str, frame: u16, request: u32) {
    let Ok(elapsed) = SystemTime::now().duration_since(UNIX_EPOCH) else { return };
    // One small write on stderr, which the broker also uses. The shell only
    // recognizes the fixed phase and integer fields of this single line.
    let line = format!("screensafe-recovery: {phase} {frame} {request} {}\n", elapsed.as_millis());
    let _ = std::io::stderr().lock().write_all(line.as_bytes());
}

struct Client {
    channel: UnixStream,
    sequence: u32,
    failed: bool,
    failure_reason: Option<String>,
    pipe: bool,
    recovery_allowed: bool,
    recovery_window: RecoveryWindow,
    short_stream: bool,
    cache: VecDeque<(u64, u16, Vec<u8>)>,
    pixel_deadline: Duration,
}

/// Called before filesystem/syscall confinement, only by the explicit local
/// prototype wrapper. Ordinary plugin invocations never acquire this channel.
pub fn initialize() -> Result<(), String> {
    if std::env::var("SCREENSAFE_SSV2_WORKER").as_deref() != Ok("1") {
        return Ok(());
    }
    if let Ok(raw) = std::env::var("SCREENSAFE_CONTROL_INPUT_FD") {
        let number = raw.parse::<u32>().map_err(|_| "invalid control input descriptor")?;
        CONTROL_INPUT.set(inherited_control_input(number)?).map_err(|_| "duplicate control input")?;
    }
    let fd = std::io::stdin().as_fd().try_clone_to_owned().map_err(|e| e.to_string())?;
    if rustix::net::sockopt::socket_type(&fd).map_err(|e| e.to_string())? != rustix::net::SocketType::SEQPACKET {
        return Err("SSVv2 needs its private sequenced-packet channel".into());
    }
    let channel = UnixStream::from(fd);
    channel.set_read_timeout(Some(Duration::from_secs(8))).map_err(|e| e.to_string())?;
    channel.set_write_timeout(Some(Duration::from_secs(2))).map_err(|e| e.to_string())?;
    let pipe = std::env::var("SCREENSAFE_SSV2_PIPE").as_deref() == Ok("1");
    CLIENT
        .set(Mutex::new(Client {
            channel,
            sequence: 0,
            failed: false,
            failure_reason: None,
            pipe,
            recovery_allowed: pipe && std::env::var("SCREENSAFE_SSV2_RECOVERY").as_deref() == Ok("1"),
            recovery_window: RecoveryWindow::default(),
            short_stream: false,
            cache: VecDeque::new(),
            pixel_deadline: Duration::from_secs(5),
        }))
        .map_err(|_| "duplicate SSVv2 channel".to_string())
}

pub fn frame(file: &File, frame: u16, width: u32, height: u32, identity: u64) -> Result<Vec<u8>, String> {
    let mut client = CLIENT.get().ok_or("SSVv2 requires the explicit prototype decoder wrapper")?.lock().map_err(|_| "SSVv2 channel poisoned")?;
    let result = client.frame(file, frame, width, height, identity);
    if client.failed {
        let _ = client.channel.shutdown(std::net::Shutdown::Both);
    }
    result
}

impl Client {
    fn frame(&mut self, file: &File, frame: u16, width: u32, height: u32, identity: u64) -> Result<Vec<u8>, String> {
        if let Some(error) = &self.failure_reason {
            return Err(error.clone());
        }
        let deadline = Instant::now() + self.pixel_deadline;
        self.short_stream = false;
        let mut result = self.request(file, frame, width, height, identity, deadline, false);
        if self.short_stream && self.recovery_allowed {
            let request = self.sequence;
            let first = result.as_ref().err().cloned().unwrap_or_else(|| "pixel stream ended early".into());
            if self.recovery_window.claim(Instant::now()) {
                recovery_event("attempted", frame, request);
                result = self.request(file, frame, width, height, identity, deadline, true);
                match &result {
                    Ok(_) => {
                        recovery_event("recovered", frame, request);
                        tell!("screensafe: video frame {frame} recovered with a fresh confined hardware decoder");
                    }
                    Err(error) => {
                        recovery_event("failed", frame, request);
                        self.failed = true;
                        result = Err(format!("{first}; one decoder recovery failed: {}", error.chars().take(300).collect::<String>()));
                    }
                }
            } else {
                recovery_event("rate-limited", frame, request);
                result = Err(format!("{first}; two decoder recoveries already attempted in five seconds"));
            }
        }
        if self.failed {
            let cause = result.as_ref().err().map(String::as_str).unwrap_or("decoder transport failed");
            let error = format!("SSVv2 frame {frame}: {}", cause.chars().take(500).collect::<String>());
            self.failure_reason = Some(error.clone());
            return Err(error);
        }
        result
    }

    #[allow(clippy::too_many_arguments)]
    fn request(&mut self, file: &File, frame: u16, width: u32, height: u32, identity: u64, deadline: Instant, recovery: bool) -> Result<Vec<u8>, String> {
        use rustix::net::{
            recvmsg, sendmsg, RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, ReturnFlags, SendAncillaryBuffer, SendAncillaryMessage, SendFlags,
        };
        if let Some(at) = self.cache.iter().position(|(id, index, _)| *id == identity && *index == frame) {
            let entry = self.cache.remove(at).unwrap();
            let owned = entry.2.clone();
            self.cache.push_back(entry);
            return Ok(owned);
        }
        self.failed = true;
        let left = remaining(deadline)?;
        let budget = if recovery {
            let millis = left.as_millis().min(5000) as u32;
            if millis == 0 {
                return Err("SSVv2 frame deadline exceeded before recovery".into());
            }
            RECOVERY | millis
        } else {
            0
        };
        self.channel.set_write_timeout(Some(left.min(Duration::from_secs(2)))).map_err(|e| e.to_string())?;
        self.sequence = self.sequence.wrapping_add(1);
        let request: Vec<u8> = [MAGIC, self.sequence, frame as u32, budget].iter().flat_map(|v| v.to_le_bytes()).collect();
        let rights = [file.as_fd()];
        let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut control = SendAncillaryBuffer::new(&mut space);
        if !control.push(SendAncillaryMessage::ScmRights(&rights)) {
            return Err("can't attach video input descriptor".into());
        }
        let sent = sendmsg(&self.channel, &[std::io::IoSlice::new(&request)], &mut control, SendFlags::NOSIGNAL).map_err(|e| e.to_string())?;
        if sent != request.len() {
            return Err("short SSVv2 request".into());
        }
        let mut response = [0u8; 32];
        let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(4))];
        let mut control = RecvAncillaryBuffer::new(&mut space);
        self.channel.set_read_timeout(Some(remaining(deadline)?)).map_err(|e| e.to_string())?;
        let received =
            recvmsg(&self.channel, &mut [std::io::IoSliceMut::new(&mut response)], &mut control, RecvFlags::CMSG_CLOEXEC).map_err(|e| e.to_string())?;
        let mut descriptors = Vec::new();
        for item in control.drain() {
            match item {
                RecvAncillaryMessage::ScmRights(rights) => descriptors.extend(rights),
                _ => return Err("unexpected SSVv2 channel metadata".into()),
            }
        }
        if received.bytes != response.len() || received.flags.intersects(ReturnFlags::TRUNC | ReturnFlags::CTRUNC) {
            return Err("invalid SSVv2 response length".into());
        }
        let words: Vec<u32> = response.chunks_exact(4).map(|v| u32::from_le_bytes(v.try_into().unwrap())).collect();
        let size = width.checked_mul(height).and_then(|n| n.checked_mul(4)).ok_or("video pixel size overflow")?;
        if words[..3] != [MAGIC, self.sequence, frame as u32] || words[7] > u32::from(self.pipe) || words[6] > 1 {
            return Err("SSVv2 decoder returned an invalid identity".into());
        }
        if words[6] == 1 {
            if words[3..6] != [0, 0, 0] || words[7] != 0 || !descriptors.is_empty() {
                return Err("invalid SSVv2 refusal".into());
            }
            self.failed = false;
            return Err("SSVv2 decoder refused this frame".into());
        }
        if words[3..6] != [width, height, size] || descriptors.len() != 1 || size > 1280 * 720 * 4 {
            return Err("SSVv2 pixel dimensions/descriptor count changed".into());
        }
        if recovery && words[7] != 0 {
            return Err("SSVv2 recovery must return a sealed snapshot".into());
        }
        let fd = descriptors.pop().unwrap();
        let mut owned = vec![0; size as usize];
        if words[7] == 0 {
            let file = File::from(fd);
            let meta = file.metadata().map_err(|e| e.to_string())?;
            let required = rustix::fs::SealFlags::WRITE | rustix::fs::SealFlags::GROW | rustix::fs::SealFlags::SHRINK | rustix::fs::SealFlags::SEAL;
            if !meta.is_file() || meta.len() != size as u64 || !rustix::fs::fcntl_get_seals(&file).map_err(|e| e.to_string())?.contains(required) {
                return Err("SSVv2 pixels are not an immutable exact-sized snapshot".into());
            }
            file.read_exact_at(&mut owned, 0).map_err(|e| e.to_string())?;
        } else {
            if rustix::net::sockopt::socket_type(&fd).map_err(|e| e.to_string())? != rustix::net::SocketType::STREAM
                || rustix::net::getsockname(&fd).map_err(|e| e.to_string())?.address_family() != rustix::net::AddressFamily::UNIX
            {
                return Err("SSVv2 pixel stream is not a private Unix stream".into());
            }
            let mut stream = UnixStream::from(fd);
            let mut at = 0;
            while at < owned.len() {
                let left = remaining(deadline)?;
                stream.set_read_timeout(Some(left)).map_err(|e| e.to_string())?;
                match stream.read(&mut owned[at..]) {
                    Ok(0) => {
                        self.short_stream = true;
                        return Err("SSVv2 pixel stream ended early".into());
                    }
                    Ok(n) => at += n,
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(format!("SSVv2 pixel stream failed: {e}")),
                }
            }
        }
        remaining(deadline)?;
        if self.pipe {
            self.cache.push_back((identity, frame, owned.clone()));
            while self.cache.len() > 12 {
                self.cache.pop_front();
            }
        }
        self.failed = false;
        Ok(owned)
    }
}

fn remaining(deadline: Instant) -> Result<Duration, String> {
    deadline.checked_duration_since(Instant::now()).filter(|left| !left.is_zero()).ok_or_else(|| "SSVv2 frame deadline exceeded".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};

    #[test]
    fn text_controls_use_a_retained_pipe_and_never_the_decoder_socket() {
        use std::os::fd::AsRawFd;
        let (reader, mut writer) = std::io::pipe().unwrap();
        let mut retained = inherited_control_input(reader.as_raw_fd() as u32).unwrap();
        drop(reader);
        writer.write_all(b"settings style=2\nquit\n").unwrap();
        drop(writer);
        let mut text = String::new();
        retained.read_to_string(&mut text).unwrap();
        assert_eq!(text, "settings style=2\nquit\n");
        let (socket, _) = UnixStream::pair().unwrap();
        assert!(inherited_control_input(socket.as_raw_fd() as u32).is_err());
        assert!(inherited_control_input(0).is_err());
    }

    fn pair() -> (Client, UnixStream) {
        let (a, b) =
            rustix::net::socketpair(rustix::net::AddressFamily::UNIX, rustix::net::SocketType::SEQPACKET, rustix::net::SocketFlags::CLOEXEC, None).unwrap();
        let channel = UnixStream::from(a);
        channel.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        (
            Client {
                channel,
                sequence: 0,
                failed: false,
                failure_reason: None,
                pipe: false,
                recovery_allowed: false,
                recovery_window: RecoveryWindow::default(),
                short_stream: false,
                cache: VecDeque::new(),
                pixel_deadline: Duration::from_millis(50),
            },
            UnixStream::from(b),
        )
    }

    fn respond(peer: UnixStream, sealed: bool, frame: u32, refusal: bool) {
        use rustix::net::{sendmsg, SendAncillaryBuffer, SendAncillaryMessage, SendFlags};
        let mut request = [0; 16];
        (&peer).read_exact(&mut request).unwrap();
        let sequence = u32::from_le_bytes(request[4..8].try_into().unwrap());
        if refusal {
            let bytes: Vec<u8> = [MAGIC, sequence, frame, 0, 0, 0, 1, 0].iter().flat_map(|v| v.to_le_bytes()).collect();
            (&peer).write_all(&bytes).unwrap();
            return;
        }
        let fd = rustix::fs::memfd_create("video-test", rustix::fs::MemfdFlags::CLOEXEC | rustix::fs::MemfdFlags::ALLOW_SEALING).unwrap();
        let mut file = File::from(fd);
        file.write_all(&[127; 16]).unwrap();
        if sealed {
            rustix::fs::fcntl_add_seals(
                &file,
                rustix::fs::SealFlags::WRITE | rustix::fs::SealFlags::GROW | rustix::fs::SealFlags::SHRINK | rustix::fs::SealFlags::SEAL,
            )
            .unwrap();
            assert!(file.write_all(&[0]).is_err());
        }
        let bytes: Vec<u8> = [MAGIC, sequence, frame, 2, 2, 16, 0, 0].iter().flat_map(|v| v.to_le_bytes()).collect();
        let rights = [file.as_fd()];
        let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut ancillary = SendAncillaryBuffer::new(&mut space);
        assert!(ancillary.push(SendAncillaryMessage::ScmRights(&rights)));
        sendmsg(&peer, &[std::io::IoSlice::new(&bytes)], &mut ancillary, SendFlags::NOSIGNAL).unwrap();
    }

    #[test]
    fn compressed_pixels_must_be_fully_sealed_and_identify_the_requested_frame() {
        for (sealed, frame, refusal, valid) in [(true, 7, false, true), (false, 7, false, false), (true, 8, false, false), (false, 7, true, false)] {
            let (mut client, peer) = pair();
            let worker = std::thread::spawn(move || respond(peer, sealed, frame, refusal));
            let input = File::open("/dev/null").unwrap();
            let result = client.frame(&input, 7, 2, 2, 1);
            assert_eq!(result.is_ok(), valid);
            assert_eq!(client.failed, !valid && !refusal);
            if let Ok(pixels) = result {
                assert_eq!(pixels, vec![127; 16]);
            }
            worker.join().unwrap();
        }
    }

    #[test]
    fn direct_stream_becomes_owned_before_guarding_and_has_a_total_deadline() {
        use rustix::net::{sendmsg, SendAncillaryBuffer, SendAncillaryMessage, SendFlags};
        for partial in [false, true] {
            let (mut client, peer) = pair();
            client.pipe = true;
            client.recovery_allowed = true;
            let worker = std::thread::spawn(move || {
                let mut request = [0; 16];
                (&peer).read_exact(&mut request).unwrap();
                let sequence = u32::from_le_bytes(request[4..8].try_into().unwrap());
                let (reader, mut writer) = UnixStream::pair().unwrap();
                let bytes: Vec<u8> = [MAGIC, sequence, 7, 2, 2, 16, 0, 1].iter().flat_map(|v| v.to_le_bytes()).collect();
                let rights = [reader.as_fd()];
                let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
                let mut control = SendAncillaryBuffer::new(&mut space);
                assert!(control.push(SendAncillaryMessage::ScmRights(&rights)));
                sendmsg(&peer, &[std::io::IoSlice::new(&bytes)], &mut control, SendFlags::NOSIGNAL).unwrap();
                if partial {
                    writer.write_all(&[127; 8]).unwrap();
                    std::thread::sleep(Duration::from_millis(100));
                } else {
                    writer.write_all(&[127; 16]).unwrap();
                    writer.write_all(&[0; 16]).unwrap();
                }
            });
            let source = File::open("/dev/null").unwrap();
            let result = client.frame(&source, 7, 2, 2, 99);
            assert_eq!(result.is_err(), partial);
            if partial {
                assert!(client.recovery_window.0.is_empty(), "a timed-out stream must not be retried");
                let error = result.as_ref().unwrap_err().clone();
                let sequence = client.sequence;
                assert_eq!(client.frame(&source, 8, 2, 2, 99).unwrap_err(), error, "prefetch fallout must retain the original failure");
                assert_eq!(client.sequence, sequence, "a failed transport is never retried");
            }
            if let Ok(mut owned) = result {
                assert_eq!(owned, vec![127; 16]);
                owned[0] = 0;
                assert_eq!(client.frame(&source, 7, 2, 2, 99).unwrap(), vec![127; 16]);
            }
            worker.join().unwrap();
        }
    }

    fn request_words(mut peer: &UnixStream) -> [u32; 4] {
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let mut bytes = [0; 16];
        peer.read_exact(&mut bytes).unwrap();
        std::array::from_fn(|i| u32::from_le_bytes(bytes[i * 4..i * 4 + 4].try_into().unwrap()))
    }

    fn packet(peer: &UnixStream, words: [u32; 8], fd: Option<std::os::fd::BorrowedFd<'_>>) {
        use rustix::net::{sendmsg, SendAncillaryBuffer, SendAncillaryMessage, SendFlags};
        let bytes: Vec<u8> = words.iter().flat_map(|v| v.to_le_bytes()).collect();
        let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut control = SendAncillaryBuffer::new(&mut space);
        let rights: Vec<_> = fd.into_iter().collect();
        if !rights.is_empty() {
            assert!(control.push(SendAncillaryMessage::ScmRights(&rights)));
        }
        sendmsg(peer, &[std::io::IoSlice::new(&bytes)], &mut control, SendFlags::NOSIGNAL).unwrap();
    }

    fn truncated(peer: &UnixStream, request: [u32; 4], delay: Duration) {
        let (reader, mut writer) = UnixStream::pair().unwrap();
        packet(peer, [MAGIC, request[1], request[2], 2, 2, 16, 0, 1], Some(reader.as_fd()));
        writer.write_all(&[33; 8]).unwrap();
        std::thread::sleep(delay);
    }

    fn snapshot(peer: &UnixStream, request: [u32; 4], case: &str) {
        let fd = rustix::fs::memfd_create("recovery-test", rustix::fs::MemfdFlags::CLOEXEC | rustix::fs::MemfdFlags::ALLOW_SEALING).unwrap();
        let mut pixels = File::from(fd);
        pixels.write_all(&[127; 16]).unwrap();
        if case != "unsealed" {
            rustix::fs::fcntl_add_seals(
                &pixels,
                rustix::fs::SealFlags::WRITE | rustix::fs::SealFlags::GROW | rustix::fs::SealFlags::SHRINK | rustix::fs::SealFlags::SEAL,
            )
            .unwrap();
        }
        let mut words = [MAGIC, request[1], request[2], 2, 2, 16, 0, 0];
        match case {
            "sequence" => words[1] += 1,
            "stream" => words[7] = 1,
            "refusal" => words[3..7].copy_from_slice(&[0, 0, 0, 1]),
            _ => (),
        }
        packet(peer, words, if case == "refusal" { None } else { Some(pixels.as_fd()) });
    }

    #[test]
    fn hardware_recovers_two_short_streams_and_rate_limits_the_third() {
        let (mut client, peer) = pair();
        client.pipe = true;
        client.recovery_allowed = true;
        client.pixel_deadline = Duration::from_secs(5);
        let worker = std::thread::spawn(move || {
            let first = request_words(&peer);
            assert_eq!(first[2..], [7, 0]);
            truncated(&peer, first, Duration::ZERO);
            let retry = request_words(&peer);
            assert_eq!(retry[1], first[1] + 1);
            assert_eq!(retry[2], 7);
            assert!((1..=5000).contains(&(retry[3] ^ RECOVERY)));
            snapshot(&peer, retry, "valid");
            let later = request_words(&peer);
            assert_eq!(later[2..], [8, 0]);
            truncated(&peer, later, Duration::ZERO);
            let retry = request_words(&peer);
            assert_eq!(retry[2], 8);
            assert_ne!(retry[3] & RECOVERY, 0);
            snapshot(&peer, retry, "valid");
            let third = request_words(&peer);
            assert_eq!(third[2..], [9, 0]);
            truncated(&peer, third, Duration::ZERO);
        });
        let input = File::open("/dev/null").unwrap();
        assert_eq!(client.frame(&input, 7, 2, 2, 1).unwrap(), vec![127; 16]);
        assert_eq!(client.recovery_window.0.len(), 1);
        assert!(!client.failed);
        assert!(client.channel.write_timeout().unwrap().unwrap() <= Duration::from_secs(2), "the existing write cap must not grow");
        assert_eq!(client.frame(&input, 7, 2, 2, 1).unwrap(), vec![127; 16]);
        assert_eq!(client.frame(&input, 8, 2, 2, 1).unwrap(), vec![127; 16]);
        let error = client.frame(&input, 9, 2, 2, 1).unwrap_err();
        assert!(error.contains("ended early"));
        assert!(error.contains("two decoder recoveries already attempted in five seconds"));
        assert_eq!(client.sequence, 5, "the third short stream must not send a recovery request");
        assert_eq!(client.frame(&input, 10, 2, 2, 1).unwrap_err(), error);
        assert_eq!(client.sequence, 5, "the original cause stays sticky after fallback");
        worker.join().unwrap();
    }

    #[test]
    fn recovery_window_expires_attempts_individually_and_reopens_after_idle_time() {
        let mut window = RecoveryWindow::default();
        let began = Instant::now();
        let mut claim = |ms| window.claim(began + Duration::from_millis(ms));
        assert!(claim(0));
        assert!(claim(4000));
        assert!(!claim(4999));
        assert!(claim(5000));
        assert!(!claim(6000), "an attempt four seconds into the first window still counts");
        assert!(claim(3_600_000), "there is no lifetime limit");
        assert!(claim(3_601_000));
    }

    #[test]
    fn software_short_streams_cannot_enable_recovery() {
        let (mut client, peer) = pair();
        client.pipe = true;
        let worker = std::thread::spawn(move || truncated(&peer, request_words(&peer), Duration::ZERO));
        let input = File::open("/dev/null").unwrap();
        assert!(client.frame(&input, 7, 2, 2, 1).unwrap_err().contains("pixel stream ended early"));
        assert!(client.failed && client.recovery_window.0.is_empty() && client.cache.is_empty());
        assert_eq!(client.sequence, 1);
        worker.join().unwrap();
    }

    #[test]
    fn recovery_requires_a_valid_sealed_snapshot_and_preserves_the_first_cause() {
        for case in ["unsealed", "sequence", "stream", "refusal"] {
            let (mut client, peer) = pair();
            client.pipe = true;
            client.recovery_allowed = true;
            client.pixel_deadline = Duration::from_secs(1);
            let worker = std::thread::spawn(move || {
                let first = request_words(&peer);
                truncated(&peer, first, Duration::ZERO);
                snapshot(&peer, request_words(&peer), case);
            });
            let input = File::open("/dev/null").unwrap();
            let error = client.frame(&input, 7, 2, 2, 1).unwrap_err();
            assert!(error.contains("pixel stream ended early; one decoder recovery failed:"), "{case}: {error}");
            assert!(client.failed && client.cache.is_empty());
            assert_eq!(client.frame(&input, 8, 2, 2, 1).unwrap_err(), error);
            assert_eq!(client.sequence, 2, "{case}");
            worker.join().unwrap();
        }
    }

    #[test]
    fn recovery_and_original_delivery_share_one_end_to_end_deadline() {
        let (mut client, peer) = pair();
        client.pipe = true;
        client.recovery_allowed = true;
        client.pixel_deadline = Duration::from_millis(800);
        let worker = std::thread::spawn(move || {
            let first = request_words(&peer);
            truncated(&peer, first, Duration::from_millis(500));
            let retry = request_words(&peer);
            assert!((1..=350).contains(&(retry[3] ^ RECOVERY)), "only the remaining budget may cross the channel");
            std::thread::sleep(Duration::from_millis(500));
            snapshot(&peer, retry, "valid");
        });
        let input = File::open("/dev/null").unwrap();
        let error = client.frame(&input, 7, 2, 2, 1).unwrap_err();
        assert!(error.contains("pixel stream ended early; one decoder recovery failed:"));
        assert!(client.cache.is_empty(), "a late complete response still cannot become pixels");
        worker.join().unwrap();
    }

    #[test]
    fn hostile_replies_never_admit_pixels_or_leave_the_channel_usable() {
        use rustix::net::{sendmsg, SendAncillaryBuffer, SendAncillaryMessage, SendFlags};
        for case in [
            "magic",
            "sequence",
            "dimensions",
            "status",
            "transport",
            "missing-fd",
            "extra-fd",
            "short",
            "oversized",
            "wrong-size",
            "partial-seals",
            "device-fd",
            "datagram-fd",
            "foreign-stream",
            "refusal-with-fd",
        ] {
            let (mut client, peer) = pair();
            client.pipe = true;
            client.recovery_allowed = true;
            let worker = std::thread::spawn(move || {
                let mut request = [0; 16];
                (&peer).read_exact(&mut request).unwrap();
                let sequence = u32::from_le_bytes(request[4..8].try_into().unwrap());
                let mut words = [MAGIC, sequence, 7, 2, 2, 16, 0, 0];
                match case {
                    "magic" => words[0] = 0,
                    "sequence" => words[1] += 1,
                    "dimensions" => words[3] = 1280,
                    "status" => words[6] = 2,
                    "transport" => words[7] = 2,
                    "datagram-fd" | "foreign-stream" => words[7] = 1,
                    "refusal-with-fd" => words[6] = 1,
                    _ => (),
                }
                let mut bytes: Vec<u8> = words.iter().flat_map(|v| v.to_le_bytes()).collect();
                if case == "short" {
                    bytes.pop();
                }
                if case == "oversized" {
                    bytes.push(0);
                }
                let fd = rustix::fs::memfd_create("hostile-video", rustix::fs::MemfdFlags::CLOEXEC | rustix::fs::MemfdFlags::ALLOW_SEALING).unwrap();
                let mut file = File::from(fd);
                file.write_all(&[127; 16]).unwrap();
                if case == "wrong-size" {
                    file.set_len(32).unwrap();
                }
                let seals = if case == "partial-seals" {
                    rustix::fs::SealFlags::GROW | rustix::fs::SealFlags::SHRINK | rustix::fs::SealFlags::SEAL
                } else {
                    rustix::fs::SealFlags::WRITE | rustix::fs::SealFlags::GROW | rustix::fs::SealFlags::SHRINK | rustix::fs::SealFlags::SEAL
                };
                rustix::fs::fcntl_add_seals(&file, seals).unwrap();
                if case == "device-fd" {
                    file = File::open("/dev/null").unwrap();
                }
                let (datagram, _) = std::os::unix::net::UnixDatagram::pair().unwrap();
                let foreign = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
                let selected = match case {
                    "datagram-fd" => datagram.as_fd(),
                    "foreign-stream" => foreign.as_fd(),
                    _ => file.as_fd(),
                };
                let rights = match case {
                    "missing-fd" => vec![],
                    "extra-fd" => vec![selected, selected],
                    _ => vec![selected],
                };
                let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(2))];
                let mut control = SendAncillaryBuffer::new(&mut space);
                if !rights.is_empty() {
                    assert!(control.push(SendAncillaryMessage::ScmRights(&rights)));
                }
                sendmsg(&peer, &[std::io::IoSlice::new(&bytes)], &mut control, SendFlags::NOSIGNAL).unwrap();
            });
            let source = File::open("/dev/null").unwrap();
            assert!(client.frame(&source, 7, 2, 2, 100).is_err(), "{case}");
            assert!(client.failed, "{case}");
            assert!(client.cache.is_empty(), "{case}");
            assert!(client.recovery_window.0.is_empty(), "hostile metadata must never trigger recovery: {case}");
            assert_eq!(client.sequence, 1, "{case}");
            worker.join().unwrap();
        }
    }
}
