// swift-tools-version: 6.1
import PackageDescription

let package = Package(
    name: "SevnContracts",
    platforms: [.macOS(.v15), .iOS(.v18)],
    products: [.library(name: "SevnContracts", targets: ["SevnContracts"])],
    targets: [
        .target(name: "SevnContracts", path: "Sources/SevnContracts"),
    ]
)
