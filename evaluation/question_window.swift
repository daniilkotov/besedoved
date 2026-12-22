import AppKit

private struct Question: Decodable {
    let number: Int
    let text: String
}

private final class QuestionView: NSView {
    var question = Question(number: 0, text: "") {
        didSet { needsDisplay = true }
    }

    override var isFlipped: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        NSColor.white.setFill()
        bounds.fill()
        guard question.number > 0 else { return }
        let number = question.number
        let paragraph = NSMutableParagraphStyle()
        paragraph.lineBreakMode = .byWordWrapping
        let text = NSAttributedString(string: question.text, attributes: [
            .foregroundColor: NSColor.black,
            .font: NSFont.systemFont(ofSize: 23),
            .paragraphStyle: paragraph,
        ])
        text.draw(with: NSRect(x: 35, y: 34, width: bounds.width - 70, height: bounds.height - 64),
                  options: [.usesLineFragmentOrigin, .usesFontLeading])
        for column in 0..<8 {
            let on = number & (1 << column) != 0
            (on ? NSColor(srgbRed: 1, green: 0, blue: 1, alpha: 1)
                : NSColor(srgbRed: 0, green: 1, blue: 1, alpha: 1)).setFill()
            NSRect(x: 36 + 12 * column, y: 12, width: 12, height: 12).fill()
        }
    }
}

@main
private struct QuestionWindow {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        let rectangle = NSRect(x: 0, y: 0, width: 730, height: 220)
        let view = QuestionView(frame: rectangle)
        let window = NSWindow(contentRect: rectangle, styleMask: [.titled], backing: .buffered, defer: false)
        window.title = "Беседовед · тестовые вопросы"
        window.isReleasedWhenClosed = false
        window.contentView = view
        window.center()
        window.makeKeyAndOrderFront(nil)
        app.activate(ignoringOtherApps: true)
        print(window.windowNumber)
        fflush(stdout)
        DispatchQueue.global().async {
            while let line = readLine() {
                guard let row = try? JSONDecoder().decode(Question.self, from: Data(line.utf8)),
                      (0...255).contains(row.number), row.text.count <= 260 else { continue }
                DispatchQueue.main.async {
                    view.question = row
                    view.displayIfNeeded()
                }
            }
            DispatchQueue.main.async { app.terminate(nil) }
        }
        app.run()
    }
}
