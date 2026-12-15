// mic-in-use: exit 0 + "in use" if any microphone is being recorded from, else exit 1 + "idle".
// Reads kAudioDevicePropertyDeviceIsRunningSomewhere (no mic permission needed).
// Checks the default input device, plus every input-only device.
// Devices with both input and output (e.g. headsets, virtual loopbacks) are only checked
// when they are the default input, because output playback (say) also makes them "running".
// -v lists every device.
import CoreAudio
import Foundation

let verbose = CommandLine.arguments.contains("-v")

func addr(_ sel: AudioObjectPropertySelector, _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

func u32(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> UInt32? {
    var a = addr(sel); var v: UInt32 = 0; var sz = UInt32(MemoryLayout<UInt32>.size)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &sz, &v) == noErr ? v : nil
}

func streamCount(_ dev: AudioObjectID, _ scope: AudioObjectPropertyScope) -> Int {
    var a = addr(kAudioDevicePropertyStreams, scope); var sz: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(dev, &a, 0, nil, &sz) == noErr else { return 0 }
    return Int(sz) / MemoryLayout<AudioStreamID>.size
}

func name(_ dev: AudioObjectID) -> String {
    var a = addr(kAudioObjectPropertyName); var s: Unmanaged<CFString>? = nil
    var sz = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    guard AudioObjectGetPropertyData(dev, &a, 0, nil, &sz, &s) == noErr, let n = s else { return "?" }
    return n.takeRetainedValue() as String
}

let sys = AudioObjectID(kAudioObjectSystemObject)
let defIn = u32(sys, kAudioHardwarePropertyDefaultInputDevice) ?? 0

var da = addr(kAudioHardwarePropertyDevices); var dsz: UInt32 = 0
AudioObjectGetPropertyDataSize(sys, &da, 0, nil, &dsz)
var devs = [AudioObjectID](repeating: 0, count: Int(dsz) / MemoryLayout<AudioObjectID>.size)
AudioObjectGetPropertyData(sys, &da, 0, nil, &dsz, &devs)

var inUse = false
for d in devs {
    let ins = streamCount(d, kAudioObjectPropertyScopeInput)
    if ins == 0 { continue }
    let outs = streamCount(d, kAudioObjectPropertyScopeOutput)
    let running = (u32(d, kAudioDevicePropertyDeviceIsRunningSomewhere) ?? 0) != 0
    let counted = d == defIn || outs == 0
    if verbose { print("\(name(d)) in=\(ins) out=\(outs) default=\(d == defIn) running=\(running) counted=\(counted)") }
    if running && counted { inUse = true }
}
print(inUse ? "in use" : "idle")
exit(inUse ? 0 : 1)
