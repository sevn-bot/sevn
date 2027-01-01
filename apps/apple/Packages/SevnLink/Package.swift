// swift-tools-version: 6.1
import PackageDescription

// Dependabot resolves the graph on Linux, where SwiftPM would reject the
// unbuilt Apple artifact. The bindings still require SevnLinkFFI to compile.
#if os(Linux)
let binaryTargets: [Target] = []
#else
let binaryTargets: [Target] = [
    .binaryTarget(name: "SevnLinkFFI", path: "SevnLinkFFI.xcframework"),
]
#endif

let package = Package(
    name: "SevnLink",
    platforms: [.macOS(.v15), .iOS(.v18)],
    products: [.library(name: "SevnLink", targets: ["SevnLink"])],
    targets: binaryTargets + [
        .target(
            name: "SevnLink",
            dependencies: binaryTargets.map { .target(name: $0.name) },
            path: "Sources/SevnLink",
            linkerSettings: [
                .linkedLibrary("c++"),
            ]
        ),
    ]
)
