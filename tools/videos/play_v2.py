#!/usr/bin/env python3
"""Local SSVv2 prototype broker: confined decode into renderer-owned pixels.

Run: play_v2.py --renderer /absolute/screensafe -- run --pack ... --videos ...
This does not install, change preferences or enable the offline-approval player.
"""
import argparse
import array
from collections import OrderedDict, deque
from contextlib import nullcontext
import fcntl
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import stat
import struct
import subprocess
import time
import unicodedata

import ssv2
from hardware import RenderNode, select_node

MAGIC = 0x32565353
REQUEST = struct.Struct('<4I')
RESPONSE = struct.Struct('<8I')
SEALS = fcntl.F_SEAL_SEAL | fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK
CACHE_FRAMES = 12
FRAME_DEADLINE = 5
RECOVERY = 0x80000000
RECOVERY_WINDOW = 5
RECOVERY_LIMIT = 2
DEFAULT_VIDEOS = Path(__file__).resolve().parents[2] / 'packs/videos/examples'
LIBRARY_SCAN_LIMIT = 4096


def library_has_videos(folder):
    """Bounded filename/type inspection only; codec parsing remains in the cage.

    Uncertain or over-budget libraries retain the caller's directory. Individual
    files are opened and validated later by the confined renderer, as before.
    """
    try:
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                if index >= LIBRARY_SCAN_LIMIT:
                    return True
                name = entry.name
                try:
                    valid = (not name.startswith('.') and len(name.encode('utf-8')) <= 255
                             and not any(unicodedata.category(c) == 'Cc' for c in name))
                except UnicodeEncodeError:
                    continue
                if valid and name.lower().endswith('.ssv') and entry.is_file(follow_symlinks=False):
                    return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return False


def default_video_source(command):
    """Use the fixed bundled library when the personal .ssv library is empty.

    This only selects the existing --videos input directory. Packs supply no
    paths or commands to this policy, and decoder/device policy is unchanged.
    """
    command = list(command)
    if not command or command[0] not in ['run', 'preview', 'check', 'render', 'thumbnail', 'catalog']:
        return command
    positions = [i for i, word in enumerate(command) if word == '--videos']
    at = positions[-1] if positions else None
    if at is not None:
        if at + 1 >= len(command):
            return command
        folder = command[at + 1]
    else:
        home = os.environ.get('HOME')
        if not home:
            return command
        folder = Path(home) / 'Videos/Screensaver'
    try:
        example = (DEFAULT_VIDEOS / 'omarchy-ad-loop.ssv').lstat()
    except OSError:
        return command
    if not stat.S_ISREG(example.st_mode) or not 0 < example.st_size <= ssv2.MAX_ARCHIVE or library_has_videos(folder):
        return command
    if at is None:
        command += ['--videos', str(DEFAULT_VIDEOS)]
    else:
        command[at + 1] = str(DEFAULT_VIDEOS)
    return command


def stamp(fd):
    s = os.fstat(fd)
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def stop_process(process, label):
    """Bound cleanup without replacing an earlier cause with a wait traceback."""
    if process.poll() is not None:return
    try:process.terminate()
    except ProcessLookupError:return
    try:process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        try:process.kill()
        except ProcessLookupError:return
        try:process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            print(f'screensafe-video: {label} did not stop within cleanup budget',file=__import__('sys').stderr,flush=True)


class Decoder:
    """One bounded subprocess, lazily consumed through pipe backpressure."""
    def __init__(self, fd, info, start, direct=False, first=None, hardware=None):
        self.next = start if first is None else first
        codec = 'h264' if info['codec'] == ssv2.H264 else 'libdav1d'
        form = 'h264' if info['codec'] == ssv2.H264 else 'obu'
        offset = info['entries'][start][0]
        if hardware is not None and info['codec']!=ssv2.H264:
            raise ValueError('the VAAPI profile accepts H.264 only')
        acceleration = ['-hwaccel','none']
        require_nv12 = ''
        if hardware is not None:
            # FFmpeg downloads NV12 on the decoder thread before the filter can
            # see the frame. This keeps VAAPI downloads out of context teardown.
            acceleration = ['-noauto_conversion_filters','-hwaccel','vaapi',
                '-hwaccel_device',str(hardware.path),'-hwaccel_output_format','nv12',
                '-hwaccel_flags','0','-extra_hw_frames','0']
            # Native H.264 software decoding produces planar YUV. Reject it
            # before the explicit scale filter can convert it to RGBA.
            require_nv12 = 'format=nv12,'
        command = ['/usr/bin/ffmpeg','-v','error','-xerror','-err_detect','explode','-nostdin',
            '-max_alloc',str(64<<20),'-threads','2','-filter_threads','1']+acceleration+[
            '-max_pixels',str(1280*720),
            '-skip_initial_bytes',str(offset),'-probesize','32','-analyzeduration','1','-fpsprobesize','0',
            '-f',form,'-c:v',codec,'-r',str(info['fps']),'-protocol_whitelist','file','-i','/input.mp4',
            '-map','0:v:0','-an','-sn','-dn','-threads','2','-vf',
            require_nv12+(f'select=gte(n\\,{first-start}),' if first is not None else '')+
            f"scale={info['width']}:{info['height']},format=rgba",
            '-frames:v',str(info['frames']-start),'-fps_mode','passthrough','-f','rawvideo','-flush_packets','1','pipe:1']
        self.output=None
        if direct:
            self.output,writer=socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)
        else:writer=subprocess.PIPE
        try:
            with ssv2.media.media_process_filter() as policy:
                cage=ssv2.media.sandbox(fd,[],policy)
                if hardware is not None:cage+=hardware.mounts();command=hardware.command(command)
                self.proc = subprocess.Popen([ssv2.media.media_launcher()]+cage+['--']+command,
                    pass_fds=(fd,policy,*(() if hardware is None else hardware.pass_fds)),
                    stdin=subprocess.DEVNULL,stdout=writer,stderr=subprocess.PIPE,start_new_session=True)
        except BaseException:
            if direct:self.output.close();writer.close()
            raise
        if direct:writer.close()
        else:self.output=self.proc.stdout
        self.selector=selectors.DefaultSelector()
        self.selector.register(self.output,selectors.EVENT_READ,'out')
        self.selector.register(self.proc.stderr,selectors.EVENT_READ,'err')
        self.pending=bytearray();self.errors=bytearray()
        self.frame_bytes=info['width']*info['height']*4

    def cpu_seconds(self):
        # Bwrap may have an outer monitor plus a PID-namespace init. Count only
        # its small descendant tree; this never accepts paths from the client.
        ticks=os.sysconf('SC_CLK_TCK');todo=[self.proc.pid];total=0
        for _ in range(8):
            if not todo:break
            pid=todo.pop()
            try:
                p=Path('/proc')/str(pid)
                fields=(p/'stat').read_text().split(') ',1)[1].split()
                total+=int(fields[11])+int(fields[12])
                todo.extend(int(x) for x in (p/'task'/str(pid)/'children').read_text().split())
            except (OSError,ValueError):pass
        return total/ticks

    def read(self, deadline):
        while len(self.pending)<self.frame_bytes:
            if time.monotonic()>=deadline:
                raise ValueError('compressed frame deadline exceeded')
            if not self.selector.get_map():
                raise ValueError('compressed decoder ended early: '+self.errors.decode(errors='replace')[-500:])
            for key,_ in self.selector.select(min(.1,max(0,deadline-time.monotonic()))):
                data=os.read(key.fd,min(65536,self.frame_bytes-len(self.pending)) if key.data=='out' else 4096)
                if not data:self.selector.unregister(key.fileobj)
                elif key.data=='out':self.pending.extend(data)
                else:
                    self.errors.extend(data)
                    if len(self.errors)>65536:raise ValueError('compressed decoder error budget exceeded')
        data=bytes(self.pending);self.pending.clear();self.next+=1
        return data

    def close(self):
        if getattr(self,'closed',False):return
        self.closed=True
        self.selector.close()
        ended = self.proc.poll()
        if ended is None:
            stop_process(self.proc, 'decoder')
        # Direct pixel delivery is consumed by Rust, so its stderr pipe has no
        # steady-state Python reader. Recover bounded codec detail before close,
        # including natural exit signals/resource failures, without polling.
        os.set_blocking(self.proc.stderr.fileno(),False)
        while len(self.errors)<65536:
            try:block=os.read(self.proc.stderr.fileno(),min(4096,65536-len(self.errors)))
            except BlockingIOError:break
            if not block:break
            self.errors.extend(block)
        detail=self.errors.decode(errors='replace')[-2048:].strip()
        if ended is not None and ended!=0:
            print(f'screensafe-video: decoder exited with status {ended}'+(': '+detail if detail else ''),file=__import__('sys').stderr,flush=True)
        elif detail:
            print('screensafe-video: decoder detail: '+detail,file=__import__('sys').stderr,flush=True)
        self.output.close();self.proc.stderr.close()


class Frames:
    """One active clip, twelve immutable frames, no total-duration RAM growth."""
    def __init__(self, hardware=None):
        self.fd=None;self.info=None;self.identity=None;self.decoder=None
        self.hardware=hardware
        self.cache=OrderedDict();self.starts=0;self.decodes=0;self.hits=0
        self.delivery=0

    def close(self):
        if self.decoder is not None:self.decoder.close();self.decoder=None
        for fd in self.cache.values():os.close(fd)
        self.cache.clear()
        if self.fd is not None:os.close(self.fd);self.fd=None
        self.identity=None

    def activate(self, fd, target):
        if fcntl.fcntl(fd,fcntl.F_GETFL)&os.O_ACCMODE != os.O_RDONLY:
            raise ValueError('compressed input descriptor must be read-only')
        identity=stamp(fd)
        if identity!=self.identity:
            self.close();self.info=ssv2.read_index(fd)
            if stamp(fd)!=identity:raise ValueError('compressed video changed while opening')
            self.fd=os.dup(fd);self.identity=identity
        if not 0<=target<self.info['frames']:
            raise ValueError('compressed frame index out of range')
        return identity

    def remember(self,index,pixels):
        snapshot=os.memfd_create('screensafe-video-frame',os.MFD_CLOEXEC|os.MFD_ALLOW_SEALING)
        try:
            at=0
            while at<len(pixels):
                written=os.write(snapshot,pixels[at:])
                if written<=0:raise OSError('short pixel snapshot write')
                at+=written
            fcntl.fcntl(snapshot,fcntl.F_ADD_SEALS,SEALS)
        except BaseException:os.close(snapshot);raise
        if index in self.cache:os.close(self.cache.pop(index))
        self.cache[index]=snapshot
        while len(self.cache)>CACHE_FRAMES:os.close(self.cache.popitem(last=False)[1])

    def frame(self, fd, target):
        identity=self.activate(fd,target)
        if target in self.cache:
            self.hits+=1;self.cache.move_to_end(target)
            return self.cache[target]
        if (self.decoder is None or target<self.decoder.next or target-self.decoder.next>=ssv2.GOP
                or self.decoder.cpu_seconds()>100):
            if self.decoder is not None:
                previous,self.decoder=self.decoder,None;previous.close()
            self.decoder=Decoder(self.fd,self.info,target//ssv2.GOP*ssv2.GOP,hardware=self.hardware);self.starts+=1
        deadline=time.monotonic()+FRAME_DEADLINE
        # A cold/random request decodes no more than one fixed GOP. Sequential
        # playback reuses the same process and decodes one new frame per request.
        while self.decoder.next<=target:
            index=self.decoder.next;pixels=self.decoder.read(deadline);self.decodes+=1
            self.remember(index,pixels)
        if stamp(self.fd)!=identity:raise ValueError('compressed video changed during decoding')
        return self.cache[target]


class StreamFrames(Frames):
    """Steady frames go straight from the cage to renderer-owned memory.

    Only skipped neighboring frames need snapshots. A renderer-side raw cache
    covers already delivered frames and variations in crop/tone.
    """
    def frame(self,fd,target,deadline=None):
        deadline=min(time.monotonic()+FRAME_DEADLINE,deadline) if deadline is not None else time.monotonic()+FRAME_DEADLINE
        identity=self.activate(fd,target)
        for index in list(self.cache):
            distance=min((target-index)%self.info['frames'],(index-target)%self.info['frames'])
            if distance>CACHE_FRAMES:os.close(self.cache.pop(index))
        if target in self.cache:
            self.hits+=1;self.delivery=0;self.cache.move_to_end(target)
            return self.cache[target]
        if (self.decoder is None or target<self.decoder.next or target-self.decoder.next>=ssv2.GOP
                or self.decoder.cpu_seconds()>100):
            if self.decoder is not None:
                previous,self.decoder=self.decoder,None;previous.close()
            base=target//ssv2.GOP*ssv2.GOP
            self.decoder=Decoder(self.fd,self.info,base,direct=True,first=target,hardware=self.hardware)
            self.decodes+=target-base;self.starts+=1
            if self.hardware is not None:
                # Establish actual hardware output before returning a stream.
                # Startup failure is a normal refusal, not a partial pixel reply.
                pixels=self.decoder.read(deadline);self.decodes+=1
                if stamp(self.fd)!=identity:raise ValueError('compressed video changed during startup')
                self.remember(target,pixels);self.delivery=0
                return self.cache[target]
        while self.decoder.next<target:
            index=self.decoder.next;pixels=self.decoder.read(deadline);self.decodes+=1
            if target-index<=8:self.remember(index,pixels)
        if stamp(self.fd)!=identity:raise ValueError('compressed video changed before delivery')
        self.decoder.next+=1;self.decodes+=1;self.delivery=1
        return self.decoder.output.fileno()


def serve(channel, renderer, delivery='pipe', hardware=None):
    frames=StreamFrames(hardware) if delivery=='pipe' else Frames(hardware);requests=0;failures=0;reported=None
    recovery_attempts=0;recent_recoveries=deque();last_stream=None
    try:
        while True:
            try:data,ancillary,flags,_=channel.recvmsg(REQUEST.size,socket.CMSG_SPACE(4*4),socket.MSG_CMSG_CLOEXEC)
            except ConnectionResetError:break
            descriptors=[]
            try:
                unexpected=False
                for level,kind,raw in ancillary:
                    if level!=socket.SOL_SOCKET or kind!=socket.SCM_RIGHTS:
                        unexpected=True
                        continue
                    a=array.array('i');a.frombytes(raw[:len(raw)//a.itemsize*a.itemsize]);descriptors.extend(a)
                if not data:break
                if unexpected or flags&(socket.MSG_TRUNC|socket.MSG_CTRUNC) or len(data)!=REQUEST.size or len(descriptors)!=1:
                    raise ValueError('invalid video request')
                magic,sequence,target,reserved=REQUEST.unpack(data)
                if magic!=MAGIC or target>=ssv2.MAX_FRAMES:
                    raise ValueError('invalid bounded video request')
                recovery_deadline=None;request_deadline=time.monotonic()+FRAME_DEADLINE
                previous_stream,last_stream=last_stream,None
                if reserved:
                    budget=reserved^RECOVERY
                    if (not 1<=budget<=FRAME_DEADLINE*1000 or hardware is None or delivery!='pipe'
                            or previous_stream is None or previous_stream[:2]!=(stamp(descriptors[0]),target)):
                        raise ValueError('invalid bounded video recovery request')
                    now=time.monotonic()
                    while recent_recoveries and now-recent_recoveries[0]>=RECOVERY_WINDOW:
                        recent_recoveries.popleft()
                    if len(recent_recoveries)>=RECOVERY_LIMIT:
                        raise ValueError('video recovery rate limit exceeded')
                    recent_recoveries.append(now)
                    recovery_deadline=min(now+budget/1000,previous_stream[2])
                    recovery_attempts+=1
                    print(f'screensafe-video: one fresh confined hardware decoder attempt for frame {target}',file=__import__('sys').stderr,flush=True)
                requests+=1
                try:
                    if recovery_deadline is not None:
                        # Discard old stream/cache/input references before a fresh
                        # cage. No simultaneous decoders, software downgrade or
                        # permission change; its first frame is a sealed snapshot.
                        retired=frames.decoder
                        frames.close()
                        if retired is None or retired.proc.poll() is None:raise ValueError('previous decoder did not stop; recovery refused')
                        if time.monotonic()>=recovery_deadline:raise ValueError('video recovery deadline exceeded')
                        fd=frames.frame(descriptors[0],target,recovery_deadline)
                        if frames.delivery!=0:raise ValueError('video recovery did not produce a complete snapshot')
                        if time.monotonic()>=recovery_deadline:raise ValueError('video recovery deadline exceeded')
                    else:fd=frames.frame(descriptors[0],target)
                    info=frames.info
                    profile='software' if hardware is None else 'hardware'
                    if profile!=reported:
                        print(json.dumps({'screensafeVideo':{'decoder':profile}}),file=__import__('sys').stderr,flush=True)
                        reported=profile
                    response=RESPONSE.pack(MAGIC,sequence,target,info['width'],info['height'],info['width']*info['height']*4,0,frames.delivery)
                    try:sent=channel.sendmsg([response],[(socket.SOL_SOCKET,socket.SCM_RIGHTS,array.array('i',[fd]))])
                    except (BrokenPipeError,ConnectionResetError):break
                    if frames.delivery==1:last_stream=(stamp(descriptors[0]),target,request_deadline)
                except InterruptedError:
                    raise
                except (ValueError,OSError) as error:
                    failures+=1;frames.close()
                    if hardware is not None and reported!='unavailable':
                        print(json.dumps({'screensafeVideo':{'decoder':'unavailable'}}),file=__import__('sys').stderr,flush=True)
                        reported='unavailable'
                    print('screensafe-video: '+str(error),file=__import__('sys').stderr,flush=True)
                    try:sent=channel.send(RESPONSE.pack(MAGIC,sequence,target,0,0,0,1,0))
                    except (BrokenPipeError,ConnectionResetError):break
                if sent!=RESPONSE.size:raise ValueError('short video response')
            finally:
                for fd in descriptors:os.close(fd)
    finally:
        stats={'requests':requests,'failures':failures,'decoderStarts':frames.starts,'decodedFrames':frames.decodes,'cacheHits':frames.hits,
            'decoderProfile':'software' if hardware is None else 'vaapi-required','recoveryAttempts':recovery_attempts}
        frames.close();print(json.dumps({'ssv2':stats}),file=__import__('sys').stderr,flush=True)


def launch(renderer, command, delivery, hardware):
    """Launch only after the trusted caller has selected and pinned authority."""
    command=default_video_source(command)
    server,client=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
    server.setsockopt(socket.SOL_SOCKET,socket.SO_SNDTIMEO,struct.pack('@ll',2,0))
    child=None;control_input=None
    try:
        env=dict(os.environ,SCREENSAFE_SSV2_WORKER='1',SCREENSAFE_SSV2_PIPE='1' if delivery=='pipe' else '0')
        env.pop('SCREENSAFE_CONTROL_INPUT_FD',None)
        env.pop('SCREENSAFE_SSV2_RECOVERY',None)
        if hardware is not None and delivery=='pipe':env['SCREENSAFE_SSV2_RECOVERY']='1'
        if command[0] in ['run','preview']:
            control_input=os.dup(0)
            kind=os.fstat(control_input).st_mode
            if not (stat.S_ISFIFO(kind) or stat.S_ISREG(kind)):
                # Standalone launches may inherit a terminal or /dev/null.
                # Retain an empty pipe instead of granting device input.
                os.close(control_input)
                control_input,writer=os.pipe();os.close(writer)
            env['SCREENSAFE_CONTROL_INPUT_FD']=str(control_input)
        child=subprocess.Popen([str(renderer)]+command,stdin=client,
            pass_fds=(() if control_input is None else (control_input,)),env=env)
        client.close();serve(server,child,delivery,hardware)
        try:
            return child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            # EOF may mean Rust rejected a pixel stream, not that it exited.
            # Never replace the first cause with a command-dumping traceback.
            print('screensafe-video: decoder channel disconnected before renderer exit',file=__import__('sys').stderr,flush=True)
            return 3
    finally:
        client.close();server.close()
        if control_input is not None:os.close(control_input)
        if child is not None and child.poll() is None:
            stop_process(child, 'renderer')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--delivery',choices=['pipe','snapshot'],default='pipe')
    parser.add_argument('--decoder',choices=['software','vaapi'],default='software')
    parser.add_argument('--device',type=Path)
    parser.add_argument('--renderer',type=Path,required=True);parser.add_argument('args',nargs=argparse.REMAINDER)
    args=parser.parse_args();command=args.args[1:] if args.args[:1]==['--'] else args.args
    if not args.renderer.is_absolute() or not args.renderer.is_file() or not command:
        parser.error('an absolute renderer and its command are required')
    if command[0] not in ['run','preview','check','render','thumbnail','catalog']:
        parser.error('unsupported video player command')
    if (args.decoder=='vaapi') != (args.device is not None):
        parser.error('--decoder vaapi requires --device; software decode accepts no GPU authority')
    def interrupted(*unused):raise InterruptedError('video broker cancelled')
    signal.signal(signal.SIGTERM,interrupted)
    with ssv2.media.ParentLifetime():
        with (select_node(args.device) if args.decoder=='vaapi' else nullcontext(None)) as hardware:
            return launch(args.renderer,command,args.delivery,hardware)


if __name__=='__main__':
    try:raise SystemExit(main())
    except (InterruptedError,KeyboardInterrupt):raise SystemExit(130)
    except (ValueError,OSError) as error:
        print(json.dumps({'screensafeVideo':{'decoder':'unavailable'}}),file=__import__('sys').stderr,flush=True)
        print('screensafe-video: '+str(error),file=__import__('sys').stderr)
        raise SystemExit(2)
