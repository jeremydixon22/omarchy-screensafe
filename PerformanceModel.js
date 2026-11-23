// Local display preferences only. No pack-provided commands or paths.
var declarations = [
  { name: "enabled", label: "Prepared playback", kind: "toggle", def: 0 },
  { name: "batteryOnly", label: "Use on battery only", kind: "toggle", def: 1 },
  { name: "maxMiB", label: "Storage limit", kind: "choice", def: 512,
    choices: ["256 MB", "512 MB", "1 GB", "2 GB"], values: [256, 512, 1024, 2048] },
  { name: "videoHardware", label: "Hardware H.264 videos", kind: "toggle", def: 0 }
]
var preparedDeclarations = declarations.filter(function(d) { return d.name !== "videoHardware" })
var videoDeclarations = declarations.filter(function(d) { return d.name === "videoHardware" })
function values(saved) {
  saved = saved && typeof saved === "object" ? saved : {}
  var out = {}
  for (var i = 0; i < declarations.length; i++) {
    var d = declarations[i]
    var v = Object.prototype.hasOwnProperty.call(saved, d.name) ? saved[d.name] : d.def
    if (typeof v !== "number" || !isFinite(v)) v = d.def
    out[d.name] = d.kind === "toggle" ? (v === 1 ? 1 : 0) : (d.values.indexOf(v) >= 0 ? v : d.def)
  }
  return out
}
function changed(saved, name, value) {
  var out = values(saved)
  if (Object.prototype.hasOwnProperty.call(out, name)) out[name] = value
  return values(out)
}

function playerCommand(pluginDir, renderer, args, hardware) {
  var command = ["/usr/bin/python3", pluginDir + "/tools/videos/play_v2.py", "--renderer", renderer]
  if (hardware) command = command.concat(["--decoder", "vaapi", "--device", "auto"])
  return command.concat(["--"], args)
}

function videoStatus(text) {
  var lines = String(text || "").slice(-4096).split("\n")
  for (var i = lines.length - 1; i >= 0; i--) {
    if (lines[i].indexOf('{"screensafeVideo":') !== 0) continue
    try {
      var data = JSON.parse(lines[i]).screensafeVideo
      if (data && ["software", "hardware", "unavailable"].indexOf(data.decoder) >= 0) return data.decoder
    } catch (e) {}
  }
  return ""
}

// Read only complete, fixed-format recovery lines from a bounded chunk.
// Null means the preceding line was clipped and must be skipped.
function videoRecoveryChunk(remainder, data) {
  if (data.length > 8192) {
    remainder = null
    data = data.slice(-8192)
  }
  var lines = data.split("\n")
  if (remainder === null) {
    if (lines.length === 1) return { remainder: null, events: [] }
    lines.shift()
  } else {
    lines[0] = remainder + lines[0]
  }
  var tail = lines.pop()
  var events = []
  for (var i = 0; i < lines.length && events.length < 8; i++) {
    var line = lines[i]
    if (line.length > 96 || !line.startsWith("screensafe-recovery: ")) continue
    var match = /^screensafe-recovery: (attempted|recovered|failed|rate-limited) (\d{1,5}) (\d{1,10}) (\d{1,15})$/.exec(line)
    if (!match) continue
    var frame = Number(match[2]), request = Number(match[3]), timeMs = Number(match[4])
    if (frame >= 65535 || request > 4294967295 || timeMs > 253402300799999) continue
    events.push({ phase: match[1], frame: frame, request: request, timeMs: timeMs })
  }
  return { remainder: tail.length <= 96 ? tail : null, events: events }
}
