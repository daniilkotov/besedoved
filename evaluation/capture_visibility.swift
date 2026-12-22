import AppKit
import CoreGraphics
import CoreMedia
import CoreVideo
import Darwin
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers
import VideoToolbox

private struct MeasurementError: LocalizedError {
    let errorDescription: String?

    init(_ message: String) { errorDescription = message }
}

private let timebase: mach_timebase_info_data_t = {
    var info = mach_timebase_info_data_t()
    mach_timebase_info(&info)
    return info
}()
private let clockKind = "darwin-mach-absolute-ns"

private func nanoseconds(_ ticks: UInt64) -> UInt64 {
    let numerator = UInt64(timebase.numer)
    let denominator = UInt64(timebase.denom)
    return ticks / denominator * numerator + ticks % denominator * numerator / denominator
}

private func jsonLine(_ row: [String: Any]) throws -> Data {
    var data = try JSONSerialization.data(withJSONObject: row, options: [.sortedKeys])
    data.append(10)
    return data
}

private func announce(_ kind: String, extra: [String: Any] = [:]) throws {
    var row = extra
    row["kind"] = kind
    row["host_clock"] = clockKind
    row["host_ns"] = nanoseconds(mach_absolute_time())
    try FileHandle.standardOutput.write(contentsOf: jsonLine(row))
}

private func savePNG(_ image: CGImage, to path: URL) throws {
    guard let output = CGImageDestinationCreateWithURL(path as CFURL, UTType.png.identifier as CFString, 1, nil) else {
        throw MeasurementError("не удалось создать PNG")
    }
    CGImageDestinationAddImage(output, image, nil)
    guard CGImageDestinationFinalize(output) else { throw MeasurementError("не удалось сохранить PNG") }
}

@available(macOS 14.0, *)
private final class WindowFrames: NSObject, SCStreamOutput, SCStreamDelegate {
    let queue = DispatchQueue(label: "besedoved-visibility-frames")
    private let crop: CGRect
    private let width: Int
    private let height: Int
    private let output: URL
    private let journal: FileHandle
    private var count = 0
    private var lastDisplayTime: UInt64 = 0
    private var initialContentRect: CGRect?
    private var failure: Error?

    init(crop: CGRect, width: Int, height: Int, output: URL) throws {
        self.crop = crop
        self.width = width
        self.height = height
        self.output = output
        let path = output.appendingPathComponent("frames.jsonl")
        try Data().write(to: path, options: [.withoutOverwriting])
        journal = try FileHandle(forWritingTo: path)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        queue.async { if self.failure == nil { self.failure = error } }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, failure == nil,
              let metadata = (CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                              as? [[SCStreamFrameInfo: Any]])?.first,
              let raw = metadata[.status] as? Int,
              SCFrameStatus(rawValue: raw) == .complete else { return }
        do {
            guard let ticks = metadata[.displayTime] as? UInt64, ticks > 0,
                  let rectProperties = metadata[.contentRect] as? NSDictionary,
                  let contentRect = CGRect(dictionaryRepresentation: rectProperties as CFDictionary),
                  let pixels = sample.imageBuffer else {
                throw MeasurementError("кадр без времени показа или геометрии окна")
            }
            try recordFrame(pixels, displayTicks: ticks, contentRect: contentRect)
        } catch { failure = error }
    }

    fileprivate func recordFrame(_ pixels: CVPixelBuffer, displayTicks: UInt64, contentRect: CGRect) throws {
        let displayed = nanoseconds(displayTicks)
        guard displayed <= nanoseconds(mach_absolute_time()) else {
            throw MeasurementError("время показа кадра опережает часы воспроизведения")
        }
        guard displayed > lastDisplayTime else { return }
        guard CVPixelBufferGetWidth(pixels) == width, CVPixelBufferGetHeight(pixels) == height,
              !contentRect.isEmpty, initialContentRect.map({ $0 == contentRect }) ?? true else {
            throw MeasurementError("размер или область окна изменились")
        }
        var full: CGImage?
        guard VTCreateCGImageFromCVPixelBuffer(pixels, options: nil, imageOut: &full) == noErr,
              let clipped = full?.cropping(to: crop) else { throw MeasurementError("не удалось выделить область кадра") }
        let file = String(format: "%05d.png", count + 1)
        try savePNG(clipped, to: output.appendingPathComponent(file))
        try journal.write(contentsOf: jsonLine(["file": file, "display_host_ns": displayed, "host_clock": clockKind]))
        initialContentRect = contentRect
        lastDisplayTime = displayed
        count += 1
        if count == 1 { try announce("first_frame", extra: ["display_host_ns": displayed]) }
    }

    func check() throws { try queue.sync { if let failure { throw failure } } }

    func finish() throws -> Int {
        try queue.sync {
            try journal.close()
            if let failure { throw failure }
            guard count > 0 else { throw MeasurementError("в тестовом окне не получено ни одного кадра") }
            return count
        }
    }
}

@main
private struct CaptureVisibility {
    static func main() async {
        do {
            let args = Array(CommandLine.arguments.dropFirst())
            if args == ["--clock"] {
                print(nanoseconds(mach_absolute_time()))
                return
            }
            guard #available(macOS 14.0, *) else { throw MeasurementError("нужна macOS 14 или новее") }
            NSApplication.shared.setActivationPolicy(.prohibited)
            if args.count == 2, args[0] == "--windows" {
                for window in try await windows(for: args[1]) {
                    let filter = SCContentFilter(desktopIndependentWindow: window)
                    let scale = CGFloat(filter.pointPixelScale)
                    let row: [String: Any] = ["window_id": window.windowID,
                                              "width_px": Int((filter.contentRect.width * scale).rounded()),
                                              "height_px": Int((filter.contentRect.height * scale).rounded())]
                    try FileHandle.standardOutput.write(contentsOf: jsonLine(row))
                }
                return
            }
            guard args.count == 8, let id = UInt32(args[0]), !args[1].isEmpty,
                  let x = Int(args[2]), let y = Int(args[3]), let width = Int(args[4]), let height = Int(args[5]),
                  let seconds = Int(args[6]), x >= 0, y >= 0, width > 0, height > 0, (1...120).contains(seconds) else {
                throw MeasurementError("ожидаются WINDOW_ID BUNDLE_ID X Y WIDTH HEIGHT SECONDS OUTPUT")
            }
            try await capture(windowID: id, bundle: args[1], crop: CGRect(x: x, y: y, width: width, height: height),
                              seconds: seconds, output: URL(fileURLWithPath: args[7], isDirectory: true))
        } catch {
            FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
            exit(EXIT_FAILURE)
        }
    }

    @available(macOS 14.0, *)
    private static func windows(for bundle: String) async throws -> [SCWindow] {
        guard CGPreflightScreenCaptureAccess() else { throw MeasurementError("macOS не дала разрешение на запись экрана") }
        let available = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        return available.windows.filter { $0.owningApplication?.bundleIdentifier == bundle && $0.windowLayer == 0 }
    }

    @available(macOS 14.0, *)
    private static func capture(windowID: UInt32, bundle: String, crop: CGRect, seconds: Int, output: URL) async throws {
        guard let window = try await windows(for: bundle).first(where: { $0.windowID == windowID }) else {
            throw MeasurementError("видимое окно указанного приложения не найдено")
        }
        let filter = SCContentFilter(desktopIndependentWindow: window)
        let scale = CGFloat(filter.pointPixelScale)
        let width = Int((filter.contentRect.width * scale).rounded())
        let height = Int((filter.contentRect.height * scale).rounded())
        guard CGRect(x: 0, y: 0, width: width, height: height).contains(crop) else {
            throw MeasurementError("область захвата выходит за границу окна")
        }
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        guard try FileManager.default.contentsOfDirectory(atPath: output.path).isEmpty else {
            throw MeasurementError("выбери новый каталог результата")
        }
        let frames = try WindowFrames(crop: crop, width: width, height: height, output: output)
        let settings = SCStreamConfiguration()
        settings.width = width
        settings.height = height
        settings.ignoreShadowsSingleWindow = true
        settings.minimumFrameInterval = CMTime(value: 1, timescale: 10)
        settings.queueDepth = 5
        settings.pixelFormat = kCVPixelFormatType_32BGRA
        settings.showsCursor = false
        settings.capturesAudio = false
        let stream = SCStream(filter: filter, configuration: settings, delegate: frames)
        try stream.addStreamOutput(frames, type: .screen, sampleHandlerQueue: frames.queue)
        try await stream.startCapture()
        do {
            try announce("capturing", extra: ["window_id": windowID])
            for _ in 0..<(seconds * 5) {
                try await Task.sleep(nanoseconds: 200_000_000)
                try frames.check()
            }
        } catch {
            try? await stream.stopCapture()
            throw error
        }
        try await stream.stopCapture()
        try announce("finished", extra: ["frames": try frames.finish()])
    }
}
