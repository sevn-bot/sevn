// swift-tools-version: 6.1
import PackageDescription

let package = Package(
    name: "SevnLink",
    platforms: [.macOS(.v15), .iOS(.v18)],
    products: [.library(name: "SevnLink", targets: ["SevnLink"])],
    targets: [
        .binaryTarget(name: "SevnLinkFFI", path: "SevnLinkFFI.xcframework"),
        .target(
            name: "SevnLink",
            dependencies: ["SevnLinkFFI"],
            path: "Sources/SevnLink"
        )
    ]
)
