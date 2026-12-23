// swift-tools-version: 6.1
import PackageDescription

let package = Package(
    name: "SevnUI",
    platforms: [.macOS(.v15), .iOS(.v18)],
    products: [.library(name: "SevnUI", targets: ["SevnUI"])],
    dependencies: [
        .package(path: "../SevnContracts"),
        .package(path: "../SevnKit"),
        .package(url: "https://github.com/a2ui-project/a2ui.git", revision: "d1ba35c41f279d59e438ca029660ea62e0dc8f71"),
        .package(url: "https://github.com/ajevans99/swift-json-schema", .upToNextMinor(from: "0.13.1")),
    ],
    targets: [
        .target(
            name: "SevnUI",
            dependencies: [
                "SevnContracts",
                "SevnKit",
                .product(name: "A2UISwiftCore", package: "a2ui"),
                .product(name: "A2UISwiftUI", package: "a2ui"),
                .product(name: "BasicCatalog", package: "a2ui"),
                .product(name: "BasicCatalogSwiftUI", package: "a2ui"),
                .product(name: "JSONSchema", package: "swift-json-schema"),
                .product(name: "OrderedJSON", package: "swift-json-schema"),
            ],
            path: "Sources/SevnUI"
        ),
    ]
)
