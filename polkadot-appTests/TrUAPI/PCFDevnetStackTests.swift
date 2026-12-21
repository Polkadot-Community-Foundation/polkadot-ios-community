import Testing
import TrUAPIHost
@testable import polkadot_app

/// Tests do not run in the Dev configuration, so the stack it ships is opened here. The core
/// refuses a config whose link or reserved-values policy does not fit its descriptor copy, and the
/// app then has no stack to run.
@Suite("PCF Devnet stack")
struct PCFDevnetStackTests {
    @Test("The PCF Devnet stack opens under the Dev build's config")
    func opensUnderTheDevBuildConfig() throws {
        _ = try TestStacks.pcfDevnet()
    }
}
