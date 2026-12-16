import CoreData
@testable import polkadot_app
import XCTest

/// Migrates a store written by `UserDataModel57`, the model devnet installs carry, to the current
/// model. The newer models come from the monorepo, which numbers them one lower, so this is the
/// only check that a devnet store still matches a shipped model and migrates by inference. A store
/// that matches none is recreated, which would pass silently and empty it.
final class UserStorageMigrationV57Tests: XCTestCase {
    private var directory: URL!

    private var storeURL: URL {
        directory.appendingPathComponent(UserStorageParams.databaseName)
    }

    override func setUpWithError() throws {
        try super.setUpWithError()

        directory = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent(UUID().uuidString, isDirectory: true)

        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: directory)
        directory = nil

        try super.tearDownWithError()
    }

    /// Rows in the entities a devnet tester would miss survive, which also shows the store was
    /// migrated rather than recreated.
    func testVersion57StoreMigratesPreservingData() throws {
        let allocatedAt = Date(timeIntervalSince1970: 1_790_000_000)

        try writeVersion57Store(allocatedAt: allocatedAt)

        // performMigration() calls fatalError on failure, so reaching the next line is part of the
        // assertion.
        makeMigrator().performMigration()

        XCTAssertFalse(makeMigrator().requiresMigration(), "the store must be at the current model")

        let context = try openContext(for: UserStorageParams.modelVersion)

        try context.performAndWait {
            let chat = try XCTUnwrap(try fetch("CDChat", in: context).first, "the chat was dropped")
            let contact = try XCTUnwrap(chat.value(forKey: "contact") as? NSManagedObject)
            XCTAssertEqual(contact.value(forKey: "username") as? String, "v57-contact")
            XCTAssertEqual(contact.value(forKey: "publicKey") as? Data, Data([0x57]))

            let voucher = try XCTUnwrap(try fetch("CDVoucher", in: context).first, "the voucher was dropped")
            XCTAssertEqual(voucher.value(forKey: "allocatedAt") as? Date, allocatedAt)

            let allowance = try XCTUnwrap(
                try fetch("CDAllowanceRecord", in: context).first,
                "the allowance record was dropped"
            )
            XCTAssertEqual(allowance.value(forKey: "domain") as? Int16, 3)
        }
    }
}

// MARK: - Helpers

private extension UserStorageMigrationV57Tests {
    /// The options `UserStorageMigrator.performMigration` opens the live store with. Without
    /// persistent history tracking Core Data opens it read-only.
    var options: [AnyHashable: Any] {
        [
            NSMigratePersistentStoresAutomaticallyOption: true,
            NSInferMappingModelAutomaticallyOption: true,
            NSPersistentHistoryTrackingKey: true
        ]
    }

    func makeMigrator() -> UserStorageMigrator {
        UserStorageMigrator(
            storeURL: storeURL,
            modelDirectory: UserStorageParams.modelDirectory,
            model: UserStorageParams.modelVersion,
            fileManager: FileManager.default
        )
    }

    func openContext(for version: UserStorageVersion) throws -> NSManagedObjectContext {
        let directory = UserStorageParams.modelDirectory
        let name = version.rawValue
        let url = Bundle.main.url(forResource: name, withExtension: "omo", subdirectory: directory)
            ?? Bundle.main.url(forResource: name, withExtension: "mom", subdirectory: directory)
        let modelURL = try XCTUnwrap(url, "\(name) is missing from \(directory) in the app bundle")
        let model = try XCTUnwrap(NSManagedObjectModel(contentsOf: modelURL))

        let coordinator = NSPersistentStoreCoordinator(managedObjectModel: model)
        try coordinator.addPersistentStore(
            ofType: NSSQLiteStoreType,
            configurationName: nil,
            at: storeURL,
            options: options
        )

        let context = NSManagedObjectContext(concurrencyType: .privateQueueConcurrencyType)
        context.persistentStoreCoordinator = coordinator
        return context
    }

    func fetch(_ entityName: String, in context: NSManagedObjectContext) throws -> [NSManagedObject] {
        try context.fetch(NSFetchRequest<NSManagedObject>(entityName: entityName))
    }

    @discardableResult
    func insert(
        _ entityName: String,
        _ values: [String: Any],
        into context: NSManagedObjectContext
    ) -> NSManagedObject {
        let object = NSEntityDescription.insertNewObject(forEntityName: entityName, into: context)
        object.setValuesForKeys(values)
        return object
    }

    /// Writes a store with the shipped `UserDataModel57`, then closes it so the migrator opens it
    /// cold, as a launch after the update does.
    func writeVersion57Store(allocatedAt: Date) throws {
        let context = try openContext(for: .version57)

        try context.performAndWait {
            let contact = insert(
                "CDChatContact",
                ["identifier": "v57-contact", "username": "v57-contact", "publicKey": Data([0x57])],
                into: context
            )
            insert("CDChat", ["identifier": "v57-chat", "createdAt": allocatedAt, "contact": contact], into: context)
            insert(
                "CDVoucher",
                ["identifier": "v57-voucher", "allocatedAt": allocatedAt, "readyAt": allocatedAt],
                into: context
            )
            insert("CDAllowanceRecord", ["identifier": "v57-allowance", "domain": Int16(3)], into: context)

            try context.save()
        }

        let coordinator = try XCTUnwrap(context.persistentStoreCoordinator)
        for store in coordinator.persistentStores {
            try coordinator.remove(store)
        }
    }
}
