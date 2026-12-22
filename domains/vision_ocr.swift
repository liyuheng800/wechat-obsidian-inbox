// Run with "swift vision_ocr.swift output.json input.jpg ...". All files are private temporary copies.
import Foundation
import Vision

guard CommandLine.arguments.count > 2 else { exit(2) }
let results = CommandLine.arguments.dropFirst(2).map { path -> String in
    autoreleasepool {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        request.usesLanguageCorrection = false
        let handler = VNImageRequestHandler(url: URL(fileURLWithPath: path), options: [:])
        do {
            try handler.perform([request])
            let lines = (request.results ?? []).prefix(100).compactMap { $0.topCandidates(1).first?.string }
            return String(lines.joined(separator: "\n").prefix(2048))
        } catch {
            return ""
        }
    }
}
let out = URL(fileURLWithPath: CommandLine.arguments[1])
do {
    try JSONEncoder().encode(results).write(to: out)
} catch {
    exit(1)
}
