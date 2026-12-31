#if os(macOS)
import Darwin
import Foundation
import SevnKit

/// Starts `uv run sevn serve --home <tmp> --port <free>` with the echo model.
final class TestHost: @unchecked Sendable {
    let home: URL
    let port: Int
    let process: Process
    let logURL: URL

    private init(home: URL, port: Int, process: Process, logURL: URL) {
        self.home = home
        self.port = port
        self.process = process
        self.logURL = logURL
    }

    static func start(link: Bool = false) async throws -> TestHost {
        let home: URL
        if link {
            home = URL(
                fileURLWithPath: "/tmp/sevn-link-host-\(UUID().uuidString.prefix(8))",
                isDirectory: true
            )
        } else {
            home = FileManager.default.temporaryDirectory
                .appendingPathComponent("sevn-test-\(UUID().uuidString)", isDirectory: true)
        }
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        let port = try freePort()
        let logURL = home.appendingPathComponent("host.log")
        FileManager.default.createFile(atPath: logURL.path, contents: nil)
        let logHandle = try FileHandle(forWritingTo: logURL)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [
            "uv", "run", "sevn", "serve",
            "--home", home.path,
            "--host", "127.0.0.1",
            "--port", String(port),
        ]
        process.currentDirectoryURL = TestPaths.repoRoot
        var environment = ProcessInfo.processInfo.environment
        environment["SEVN_DEV"] = "1"
        environment["SEVN_TEST_MODEL"] = "echo"
        environment["SEVN_HOME"] = home.path
        environment["SEVN_SECRETS__BACKEND"] = "age-file"
        if link {
            let binary = TestPaths.repoRoot.appendingPathComponent("link/target/debug/sevn-link")
            guard FileManager.default.isExecutableFile(atPath: binary.path) else {
                throw NSError(
                    domain: "TestHost",
                    code: 6,
                    userInfo: [
                        NSLocalizedDescriptionKey:
                            "missing sevn-link binary: \(binary.path); run `cargo build --manifest-path link/Cargo.toml --bin sevn-link`"
                    ]
                )
            }
            environment["SEVN_LINK__BINARY"] = binary.path
            environment["SEVN_LINK__ENABLED"] = "1"
        } else {
            environment.removeValue(forKey: "SEVN_LINK__BINARY")
            environment["SEVN_LINK__ENABLED"] = "0"
        }
        process.environment = environment
        process.standardOutput = logHandle
        process.standardError = logHandle
        try process.run()
        let host = TestHost(home: home, port: port, process: process, logURL: logURL)
        let ready = await host.waitReady(timeout: 25)
        if !ready {
            let log = (try? String(contentsOf: logURL, encoding: .utf8)) ?? ""
            await host.stop()
            throw NSError(
                domain: "TestHost",
                code: 1,
                userInfo: [NSLocalizedDescriptionKey: "host did not become ready\n\(log.suffix(2000))"]
            )
        }
        if link {
            let sock = home.appendingPathComponent("run/link.sock")
            let deadline = Date().addingTimeInterval(5)
            while !FileManager.default.fileExists(atPath: sock.path) && Date() < deadline {
                try? await Task.sleep(nanoseconds: 20_000_000)
            }
            if !FileManager.default.fileExists(atPath: sock.path) {
                let log = (try? String(contentsOf: logURL, encoding: .utf8)) ?? ""
                await host.stop()
                throw NSError(
                    domain: "TestHost",
                    code: 7,
                    userInfo: [NSLocalizedDescriptionKey: "sevn-link did not start\n\(log.suffix(2000))"]
                )
            }
        }
        return host
    }
    var token: String {
        get throws {
            try TokenFile.read(home: home)
        }
    }

    var websocketURL: URL {
        URL(string: "ws://127.0.0.1:\(port)/ws")!
    }

    private func waitReady(timeout: TimeInterval) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if !process.isRunning, process.terminationReason == .exit {
                return false
            }
            if let url = URL(string: "http://127.0.0.1:\(port)/health") {
                var request = URLRequest(url: url)
                request.timeoutInterval = 1
                if let (_, response) = try? await URLSession.shared.data(for: request),
                   (response as? HTTPURLResponse)?.statusCode == 200,
                   FileManager.default.fileExists(atPath: home.appendingPathComponent("run/token").path) {
                    return true
                }
            }
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        return false
    }

    func stop() async {
        if process.isRunning {
            process.terminate()
            let deadline = Date().addingTimeInterval(3)
            while process.isRunning && Date() < deadline {
                try? await Task.sleep(nanoseconds: 50_000_000)
            }
            if process.isRunning {
                kill(process.processIdentifier, SIGKILL)
            }
        }
    }

    private static func freePort() throws -> Int {
        let descriptor = socket(AF_INET, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw NSError(domain: "TestHost", code: 2) }
        defer { close(descriptor) }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = 0
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        let size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafeMutablePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                bind(descriptor, sockaddrPointer, size)
            }
        }
        guard bound == 0 else { throw NSError(domain: "TestHost", code: 3) }
        var actual = sockaddr_in()
        var actualSize = socklen_t(MemoryLayout<sockaddr_in>.size)
        let named = withUnsafeMutablePointer(to: &actual) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                getsockname(descriptor, sockaddrPointer, &actualSize)
            }
        }
        guard named == 0 else { throw NSError(domain: "TestHost", code: 4) }
        return Int(UInt16(bigEndian: actual.sin_port))
    }
}
#endif
