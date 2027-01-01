import Foundation

struct Summary: Decodable, Sendable {
    let checked: TimeInterval
    let stale: Bool
    let online: Int
    let devices: Int
    let healthy: Int
    let failed: Int
    let services: Int

    var unknown: Int { services - healthy - failed }
    var checkedAt: Date { Date(timeIntervalSince1970: checked) }

    static let sample = Summary(checked: 0, stale: false, online: 2, devices: 3,
                                healthy: 11, failed: 1, services: 12)

    static var endpoint: URL? {
        guard let raw = Bundle.main.object(forInfoDictionaryKey: "TownWatchURL") as? String,
              let url = URL(string: raw), let host = url.host?.lowercased(),
              url.scheme == "http" || url.scheme == "https",
              url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
              isLocal(host) else { return nil }
        return url.appending(path: "api/watch/summary")
    }

    static func isLocal(_ host: String) -> Bool {
        if host.hasSuffix(".local") || host.hasSuffix(".lan") { return true }
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        let octets = parts.compactMap { UInt8($0) }
        guard parts.count == 4, octets.count == 4,
              octets.map({ String($0) }).joined(separator: ".") == host else { return false }
        return octets[0] == 10 || (octets[0] == 172 && (16...31).contains(octets[1]))
            || (octets[0] == 192 && octets[1] == 168)
    }

    static func fetch() async throws -> Summary {
        guard let endpoint else { throw URLError(.badURL) }
        var request = URLRequest(url: endpoint, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 6)
        request.httpShouldHandleCookies = false
        request.allowsCellularAccess = false
        let session = URLSession(configuration: .ephemeral, delegate: NoRedirect(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (data, response) = try await session.data(for: request)
        guard (response as? HTTPURLResponse)?.statusCode == 200, data.count < 4096 else {
            throw URLError(.badServerResponse)
        }
        let value = try JSONDecoder().decode(Summary.self, from: data)
        guard (0...100000).contains(value.devices), (0...100000).contains(value.services),
              (0...value.devices).contains(value.online), (0...value.services).contains(value.healthy),
              (0...(value.services - value.healthy)).contains(value.failed),
              value.checked > 0, value.checkedAt.timeIntervalSinceNow < 60 else {
            throw URLError(.cannotParseResponse)
        }
        return value
    }
}

private final class NoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
