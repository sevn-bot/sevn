// swift-tools-version: 6.1
import PackageDescription

let package = Package(
    name: "SevnKit",
    platforms: [.macOS(.v15), .iOS(.v18)],
    products: [.library(name: "SevnKit", targets: ["SevnKit"])],
    dependencies: [
        .package(path: "../SevnContracts"),
        .package(path: "../SevnLink"),
        .package(url: "https://github.com/groue/GRDB.swift.git", exact: "7.12.1"),
    ],
    targets: [
        .target(
            name: "SevnKit",
            dependencies: [
                "SevnContracts",
                .product(name: "SevnLink", package: "SevnLink"),
                .product(name: "GRDB", package: "GRDB.swift"),
            ],
            path: "Sources/SevnKit"
        ),
    ]
)
