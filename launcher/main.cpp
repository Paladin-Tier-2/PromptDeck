#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <iostream>
#include <optional>
#include <poll.h>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

namespace {

constexpr std::string_view kSocketName = "promptdeck.sock";
constexpr std::string_view kShowRequest = "show\n";
constexpr auto kConnectTimeout = std::chrono::milliseconds(80);
constexpr int kExitNotFound = 127;
constexpr int kExitExecError = 126;

using Clock = std::chrono::steady_clock;

class UniqueFd {
public:
    explicit UniqueFd(int fd = -1) : fd_(fd) {}
    ~UniqueFd() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }

    UniqueFd(const UniqueFd&) = delete;
    UniqueFd& operator=(const UniqueFd&) = delete;

    int get() const { return fd_; }
    explicit operator bool() const { return fd_ >= 0; }

private:
    int fd_;
};

int remaining_ms(Clock::time_point deadline) {
    const auto now = Clock::now();
    if (now >= deadline) {
        return 0;
    }
    const auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now);
    return static_cast<int>(ms.count()) + 1;
}

std::string resolve_socket_path() {
    std::string runtime_dir;
    if (const char* xdg = std::getenv("XDG_RUNTIME_DIR"); xdg != nullptr && xdg[0] != '\0') {
        runtime_dir = xdg;
    } else {
        runtime_dir = "/run/user/" + std::to_string(::geteuid());
    }

    while (runtime_dir.size() > 1 && runtime_dir.back() == '/') {
        runtime_dir.pop_back();
    }

    if (runtime_dir == "/") {
        return "/" + std::string(kSocketName);
    }
    return runtime_dir + "/" + std::string(kSocketName);
}

bool wait_writable(int fd, Clock::time_point deadline) {
    while (true) {
        const int timeout = remaining_ms(deadline);
        if (timeout <= 0) {
            return false;
        }
        pollfd pfd{};
        pfd.fd = fd;
        pfd.events = POLLOUT;
        const int rc = ::poll(&pfd, 1, timeout);
        if (rc > 0) {
            return true;
        }
        if (rc == 0) {
            return false;
        }
        if (errno != EINTR) {
            return false;
        }
    }
}

bool request_existing_daemon(const std::string& path) {
    sockaddr_un addr{};
    if (path.empty() || path.size() >= sizeof(addr.sun_path)) {
        return false;
    }
    addr.sun_family = AF_UNIX;
    std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);

    int raw_fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (raw_fd < 0) {
        return false;
    }
    UniqueFd fd(raw_fd);

    const auto deadline = Clock::now() + kConnectTimeout;

    while (true) {
        const int rc = ::connect(fd.get(), reinterpret_cast<const sockaddr*>(&addr), sizeof(addr));
        if (rc == 0) {
            break;
        }
        if (errno == EINTR) {
            if (remaining_ms(deadline) <= 0) {
                return false;
            }
            continue;
        }
        if (errno != EINPROGRESS && errno != EAGAIN) {
            return false;
        }
        if (!wait_writable(fd.get(), deadline)) {
            return false;
        }
        int so_error = 0;
        socklen_t len = sizeof(so_error);
        if (::getsockopt(fd.get(), SOL_SOCKET, SO_ERROR, &so_error, &len) < 0 || so_error != 0) {
            return false;
        }
        break;
    }

    size_t sent = 0;
    while (sent < kShowRequest.size()) {
        const char* data = kShowRequest.data() + sent;
        const size_t remaining = kShowRequest.size() - sent;
        const ssize_t n = ::send(fd.get(), data, remaining, MSG_NOSIGNAL);
        if (n > 0) {
            sent += static_cast<size_t>(n);
            continue;
        }
        if (n == 0) {
            return false;
        }
        if (errno == EINTR) {
            if (remaining_ms(deadline) <= 0) {
                return false;
            }
            continue;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            if (!wait_writable(fd.get(), deadline)) {
                return false;
            }
            continue;
        }
        return false;
    }

    return true;
}

std::optional<struct stat> stat_path(const char* path) {
    struct stat st{};
    if (::stat(path, &st) != 0) {
        return std::nullopt;
    }
    return st;
}

bool same_file(const struct stat& a, const struct stat& b) {
    return a.st_dev == b.st_dev && a.st_ino == b.st_ino;
}

bool is_usable_cli(const std::string& path, const std::optional<struct stat>& self_stat) {
    if (path.empty()) {
        return false;
    }
    struct stat st{};
    if (::stat(path.c_str(), &st) != 0) {
        return false;
    }
    if (!S_ISREG(st.st_mode)) {
        return false;
    }
    if (::access(path.c_str(), X_OK) != 0) {
        return false;
    }
    if (self_stat.has_value() && same_file(st, *self_stat)) {
        return false;
    }
    return true;
}

std::string resolve_fallback_cli() {
    const auto self_stat = stat_path("/proc/self/exe");

    if (const char* override_cli = std::getenv("PROMPTDECK_CLI");
        override_cli != nullptr && override_cli[0] != '\0') {
        const std::string candidate(override_cli);
        if (is_usable_cli(candidate, self_stat)) {
            return candidate;
        }
        return "";
    }

    const char* path_env = std::getenv("PATH");
    if (path_env != nullptr) {
        const std::string_view paths(path_env);
        size_t start = 0;
        while (start <= paths.size()) {
            const size_t colon = paths.find(':', start);
            const std::string_view entry = (colon == std::string_view::npos)
                ? paths.substr(start)
                : paths.substr(start, colon - start);

            const std::string dir = entry.empty() ? "." : std::string(entry);
            const std::string candidate = (dir.back() == '/')
                ? dir + "promptdeck"
                : dir + "/promptdeck";

            if (is_usable_cli(candidate, self_stat)) {
                return candidate;
            }

            if (colon == std::string_view::npos) {
                break;
            }
            start = colon + 1;
        }
    }

#ifdef PROMPTDECK_DEFAULT_CLI
    {
        const std::string candidate(PROMPTDECK_DEFAULT_CLI);
        if (is_usable_cli(candidate, self_stat)) {
            return candidate;
        }
    }
#endif

    return "";
}

int exec_fallback(int argc, char* argv[]) {
    std::string cli = resolve_fallback_cli();
    if (cli.empty()) {
        if (const char* override_cli = std::getenv("PROMPTDECK_CLI");
            override_cli != nullptr && override_cli[0] != '\0') {
            std::cerr << "promptdeck-launcher: invalid PROMPTDECK_CLI: " << override_cli << '\n';
        } else {
            std::cerr << "promptdeck-launcher: no fallback promptdeck CLI found\n";
        }
        return kExitNotFound;
    }

    std::vector<char*> args;
    args.reserve(static_cast<size_t>(argc) + 1);
    args.push_back(cli.data());
    for (int i = 1; i < argc; ++i) {
        args.push_back(argv[i]);
    }
    args.push_back(nullptr);

    ::execv(cli.c_str(), args.data());
    std::cerr << "promptdeck-launcher: failed to execute " << cli << ": "
              << std::strerror(errno) << '\n';
    return kExitExecError;
}

} // namespace

int main(int argc, char* argv[]) {
    if (argc == 1 && request_existing_daemon(resolve_socket_path())) {
        return 0;
    }
    return exec_fallback(argc, argv);
}
