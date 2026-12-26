import Foundation
import Network

// Prints whether the current connection is expensive (such as a phone hotspot) or constrained
// (Low Data Mode), then exits. Interface names, SSIDs and addresses are never read or printed.
// The caller stops this program after 5 seconds, so give up a little earlier.
let updateTimeoutSeconds = 3.0

let queue = DispatchQueue(label: "com.combsmith.cloudalbumsync.network-cost")
let monitor = NWPathMonitor()
monitor.pathUpdateHandler = { path in
    print("{\"expensive\": \(path.isExpensive), \"constrained\": \(path.isConstrained)}")
    exit(EXIT_SUCCESS)
}
queue.asyncAfter(deadline: .now() + updateTimeoutSeconds) {
    FileHandle.standardError.write(Data("no network path update received\n".utf8))
    exit(EXIT_FAILURE)
}
monitor.start(queue: queue)
dispatchMain()
