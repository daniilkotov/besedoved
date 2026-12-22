import AVFoundation
import CoreGraphics
import CoreMedia
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers
import Vision

struct Packet: Encodable {
    let kind: String
    let source: String?
    let start: Double?
    let pcm: String?
}

struct VisualPacket: Encodable {
    let kind: String
    var status: String? = nil
    var start: Double? = nil
    var file: String? = nil
    var text: [String]? = nil
}

final class AudioOutput: NSObject, SCStreamOutput, SCStreamDelegate {
    let queue = DispatchQueue(label: "skladno.live.audio")
    private let hostClock = CMClockGetHostTimeClock()
    private var epoch: Double?
    private var nextSampleTime: [String: Double] = [:]
    private let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000,
                                       channels: 1, interleaved: true)!
    private var converters: [String: AVAudioConverter] = [:]

    private func send<T: Encodable>(_ packet: T) {
        if let data = try? JSONEncoder().encode(packet) {
            FileHandle.standardOutput.write(data + Data([10]))
        }
    }

    func status(_ kind: String) {
        queue.sync { send(Packet(kind: kind, source: nil, start: nil, pcm: nil)) }
    }

    func visualStatus(_ status: String) {
        queue.sync { send(VisualPacket(kind: "visual_status", status: status)) }
    }

    func visualTimestamp(at uptime: Double) -> Double? {
        queue.sync { epoch.map { max(0, uptime - $0) } }
    }

    func visualFrame(start: Double, file: String, text: [String]?) {
        queue.sync { send(VisualPacket(kind: "screenshot", start: start, file: file, text: text)) }
    }

    func emit(_ input: AVAudioPCMBuffer, source: String, hostStart: Double?) {
        let duration = Double(input.frameLength) / input.format.sampleRate
        if converters[source]?.inputFormat != input.format {
            converters[source] = AVAudioConverter(from: input.format, to: target)
        }
        let capacity = AVAudioFrameCount(ceil(duration * target.sampleRate)) + 32
        guard let converter = converters[source],
              let output = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return }
        var sent = false
        var error: NSError?
        converter.convert(to: output, error: &error) { _, status in
            status.pointee = sent ? .noDataNow : .haveData
            if sent { return nil }
            sent = true
            return input
        }
        guard error == nil, output.frameLength > 0, let samples = output.int16ChannelData else { return }
        // A delayed callback can deliver several buffers at once. Position the buffers
        // by their capture clock so they never pile up at the time the callbacks ran.
        let captureStart = hostStart.flatMap { $0.isFinite ? $0 : nil }
            ?? nextSampleTime[source] ?? (CMClockGetTime(hostClock).seconds - duration)
        nextSampleTime[source] = captureStart + duration
        let origin = epoch ?? captureStart
        epoch = origin
        let data = Data(bytes: samples[0], count: Int(output.frameLength) * 2)
        send(Packet(kind: "audio", source: source, start: max(0, captureStart - origin),
                    pcm: data.base64EncodedString()))
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer,
                of type: SCStreamOutputType) {
        guard type == .audio, sample.isValid,
              let description = sample.formatDescription, sample.numSamples > 0,
              let buffer = AVAudioPCMBuffer(pcmFormat: AVAudioFormat(cmAudioFormatDescription: description),
                                            frameCapacity: AVAudioFrameCount(sample.numSamples)) else { return }
        buffer.frameLength = buffer.frameCapacity
        guard CMSampleBufferCopyPCMDataIntoAudioBufferList(sample, at: 0,
                    frameCount: Int32(sample.numSamples), into: buffer.mutableAudioBufferList) == noErr else { return }
        let presentation = sample.presentationTimeStamp
        let hostStart = stream.synchronizationClock.map { clock in
            CMSyncConvertTime(presentation, from: clock, to: hostClock).seconds
        }
        emit(buffer, source: "call", hostStart: hostStart)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        fputs("Захват звука звонка прерван: \(error.localizedDescription)\n", stderr)
        exit(1)
    }
}

struct FrameSelection {
    private var previous: [UInt8]?
    private var saved: [UInt8]?
    private var savedAt = -Double.infinity

    private func distance(_ a: [UInt8], _ b: [UInt8]) -> Double {
        let difference = zip(a, b).reduce(0) { $0 + abs(Int($1.0) - Int($1.1)) }
        return Double(difference) / (Double(a.count) * 255)
    }

    mutating func shouldSave(_ pixels: [UInt8], at time: Double) -> Bool {
        defer { previous = pixels }
        guard !pixels.isEmpty, let previous, previous.count == pixels.count,
              (pixels.max() ?? 0) - (pixels.min() ?? 0) > 12,
              time - savedAt >= 12, distance(previous, pixels) < 0.025 else { return false }
        return saved.map { distance($0, pixels) >= 0.075 } ?? true
    }

    mutating func didSave(_ pixels: [UInt8], at time: Double) {
        saved = pixels
        savedAt = time
    }
}

func thumbnail(_ image: CGImage) -> [UInt8]? {
    let width = 24
    let height = 16
    var pixels = [UInt8](repeating: 0, count: width * height)
    let drawn = pixels.withUnsafeMutableBytes { buffer -> Bool in
        guard let context = CGContext(data: buffer.baseAddress, width: width, height: height,
                                      bitsPerComponent: 8, bytesPerRow: width,
                                      space: CGColorSpaceCreateDeviceGray(),
                                      bitmapInfo: CGImageAlphaInfo.none.rawValue) else { return false }
        context.interpolationQuality = .medium
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        return true
    }
    return drawn ? pixels : nil
}

func readFrameText(_ image: CGImage) throws -> [String] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    if let supported = try? request.supportedRecognitionLanguages() {
        let languages = ["ru-RU", "en-US"].filter { supported.contains($0) }
        if !languages.isEmpty { request.recognitionLanguages = languages }
    }
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    return (request.results ?? []).prefix(18).compactMap { observation in
        guard let match = observation.topCandidates(1).first, match.confidence >= 0.45 else { return nil }
        return String(match.string.prefix(150))
    }
}

func frameJPEG(_ image: CGImage) -> Data? {
    let bytes = NSMutableData()
    guard let destination = CGImageDestinationCreateWithData(bytes, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
    let options = [kCGImageDestinationLossyCompressionQuality: 0.82] as CFDictionary
    CGImageDestinationAddImage(destination, image, options)
    return CGImageDestinationFinalize(destination) ? bytes as Data : nil
}

func recordScreenshots(source: String, title: String, directory: URL, output: AudioOutput) async {
    var selection = FrameSelection()
    var selected: SCWindow?
    var sequence = 1
    var waiting: String?
    do {
        while !Task.isCancelled {
            let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
            let windows = content.windows.filter { window in
                window.owningApplication?.bundleIdentifier == source && window.windowLayer == 0 &&
                window.frame.width >= 320 && window.frame.height >= 200 &&
                !(window.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }
            let window: SCWindow
            if let pinned = selected {
                guard let current = windows.first(where: { $0.windowID == pinned.windowID && $0.title == pinned.title }) else {
                    output.visualStatus("window_unavailable")
                    return
                }
                window = current
            } else {
                let matches = windows.filter { title.isEmpty || $0.title == title }
                guard matches.count == 1, let match = matches.first else {
                    let status = matches.isEmpty ? "window_not_found" : "window_ambiguous"
                    if waiting != status { output.visualStatus(status) }
                    waiting = status
                    try await Task.sleep(for: .seconds(3))
                    continue
                }
                selected = match
                window = match
                output.visualStatus("ready")
            }

            let configuration = SCStreamConfiguration()
            let scale = min(1, 1600 / max(window.frame.width, window.frame.height))
            configuration.width = Int(window.frame.width * scale)
            configuration.height = Int(window.frame.height * scale)
            configuration.showsCursor = false
            configuration.ignoreShadowsSingleWindow = true
            let image = try await SCScreenshotManager.captureImage(
                contentFilter: SCContentFilter(desktopIndependentWindow: window), configuration: configuration)
            try Task.checkCancellation()
            let time = CMClockGetTime(CMClockGetHostTimeClock()).seconds
            if let pixels = thumbnail(image), selection.shouldSave(pixels, at: time),
               let start = output.visualTimestamp(at: time), let jpeg = frameJPEG(image) {
                let file = String(format: "frame-%04d.jpg", sequence)
                let text = try? readFrameText(image)
                try Task.checkCancellation()
                try jpeg.write(to: directory.appendingPathComponent(file), options: .atomic)
                output.visualFrame(start: start, file: file, text: text)
                selection.didSave(pixels, at: time)
                sequence += 1
            }
            try await Task.sleep(for: .seconds(3))
        }
    } catch is CancellationError {
        return
    } catch {
        output.visualStatus("capture_failed")
    }
}

func fail(_ message: String) -> Never {
    fputs(message + "\n", stderr)
    exit(1)
}

func waitForCallFilter(source: String, seconds: UInt64, owner: pid_t, output: AudioOutput) async throws -> SCContentFilter? {
    let deadline = ProcessInfo.processInfo.systemUptime + Double(seconds)
    var announced = false
    while getppid() == owner {
        let content = try await SCShareableContent.current
        let applications = content.applications.filter { $0.bundleIdentifier == source }
        if let display = content.displays.first, !applications.isEmpty {
            return SCContentFilter(display: display, including: applications, exceptingWindows: [])
        }
        guard ProcessInfo.processInfo.systemUptime < deadline else {
            fail("Приложение звонка \(source) не появилось за время ожидания. Открой его и повтори запуск.")
        }
        if !announced {
            output.status("waiting_app")
            announced = true
        }
        try await Task.sleep(for: .milliseconds(400))
    }
    return nil
}

let arguments = CommandLine.arguments
guard [4, 6].contains(arguments.count), let seconds = UInt64(arguments[2]), (1...7200).contains(seconds),
      let waitSeconds = UInt64(arguments[3]), waitSeconds <= 3600 else {
    fail("Использование: capture <room|bundle-id> <seconds> <wait-seconds> [screenshots-directory window-title]")
}
let source = arguments[1]
let owner = getppid()
if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
    guard await AVCaptureDevice.requestAccess(for: .audio) else { fail("Разреши доступ к микрофону в macOS.") }
} else if AVCaptureDevice.authorizationStatus(for: .audio) != .authorized {
    fail("Разреши доступ к микрофону в macOS.")
}

let output = AudioOutput()
var callStream: SCStream?
do {
    if source != "room" {
        if !CGPreflightScreenCaptureAccess() && !CGRequestScreenCaptureAccess() {
            fail("Разреши захват системного звука в macOS и повтори запуск.")
        }
        guard let filter = try await waitForCallFilter(source: source, seconds: waitSeconds, owner: owner,
                                                       output: output), getppid() == owner else { exit(0) }
        let configuration = SCStreamConfiguration()
        configuration.capturesAudio = true
        configuration.excludesCurrentProcessAudio = true
        configuration.sampleRate = 16_000
        configuration.channelCount = 1
        let stream = SCStream(filter: filter, configuration: configuration, delegate: output)
        try stream.addStreamOutput(output, type: .audio, sampleHandlerQueue: output.queue)
        let start: () async throws -> Void = stream.startCapture
        try await start()
        callStream = stream
    }
    let engine = AVAudioEngine()
    let microphone = engine.inputNode
    let format = microphone.outputFormat(forBus: 0)
    guard format.sampleRate > 0, format.channelCount > 0 else { fail("Доступный микрофон не найден.") }
    microphone.installTap(onBus: 0, bufferSize: 4096, format: format) { buffer, timestamp in
        let hostStart = timestamp.isHostTimeValid ? AVAudioTime.seconds(forHostTime: timestamp.hostTime) : nil
        output.queue.sync { output.emit(buffer, source: "mic", hostStart: hostStart) }
    }
    try engine.start()
    output.status("ready")
    let screenshots = arguments.count == 6 && source != "room" ? Task.detached(priority: .utility) {
        await recordScreenshots(source: source, title: arguments[5],
                                directory: URL(fileURLWithPath: arguments[4], isDirectory: true), output: output)
    } : nil
    defer { screenshots?.cancel() }
    let deadline = ProcessInfo.processInfo.systemUptime + Double(seconds)
    while ProcessInfo.processInfo.systemUptime < deadline && getppid() == owner {
        try await Task.sleep(for: .milliseconds(500))
    }
    screenshots?.cancel()
    microphone.removeTap(onBus: 0)
    engine.stop()
    if let stream = callStream {
        let stop: () async throws -> Void = stream.stopCapture
        try await stop()
    }
} catch {
    fail(error.localizedDescription)
}
