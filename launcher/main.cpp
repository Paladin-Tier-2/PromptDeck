#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <poll.h>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

namespace {

constexpr std::string_view kShowRequest = "show\n";
constexpr auto kTimeout = std::chrono::milliseconds(80);
using Clock = std::chrono::steady_clock;

class UniqueFd {
public:
    explicit UniqueFd(int fd) : fd_(fd) {}
    ~UniqueFd() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }
    UniqueFd(const UniqueFd&) = delete;
    UniqueFd& operator=(const UniqueFd&) = delete;
    int get() const { return fd_; }

private:
    int fd_;
};

int remaining_ms(Clock::time_point deadline) {
    const auto now = Clock::now();
    if (now >= deadline) {
        return 0;
    }
    return static_cast<int>(std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now).count()) + 1;
}

bool wait_writable(int fd, Clock::time_point deadline) {
    int rc = 0;
    do {
        const int timeout = remaining_ms(deadline);
        if (timeout <= 0) {
            return false;
        }
        pollfd pfd{fd, POLLOUT, 0};
        rc = ::poll(&pfd, 1, timeout);
    } while (rc < 0 && errno == EINTR);
    return rc > 0;
}

std::string socket_path() {
    const char* xdg = std::getenv("XDG_RUNTIME_DIR");
    const std::string dir = (xdg != nullptr && xdg[0] != '\0')
        ? xdg
        : "/run/user/" + std::to_string(::geteuid());
    return dir + "/promptdeck.sock";
}

bool send_show_request(const std::string& path) {
    sockaddr_un addr{};
    if (path.size() >= sizeof(addr.sun_path)) {
        return false;
    }
    addr.sun_family = AF_UNIX;
    std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);

    UniqueFd fd(::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0));
    if (fd.get() < 0) {
        return false;
    }

    const auto deadline = Clock::now() + kTimeout;
    int rc = 0;
    do {
        rc = ::connect(fd.get(), reinterpret_cast<const sockaddr*>(&addr), sizeof(addr));
    } while (rc < 0 && errno == EINTR && remaining_ms(deadline) > 0);

    if (rc < 0) {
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
    }

    size_t sent = 0;
    while (sent < kShowRequest.size()) {
        const ssize_t n = ::send(fd.get(), kShowRequest.data() + sent, kShowRequest.size() - sent, MSG_NOSIGNAL);
        if (n > 0) {
            sent += static_cast<size_t>(n);
        } else if (n < 0 && errno == EINTR && remaining_ms(deadline) > 0) {
            continue;
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) && wait_writable(fd.get(), deadline)) {
            continue;
        } else {
            return false;
        }
    }
    return true;
}

bool is_executable_other(const std::string& path, bool has_self, const struct stat& self) {
    struct stat st{};
    return !path.empty()
        && ::stat(path.c_str(), &st) == 0
        && S_ISREG(st.st_mode)
        && ::access(path.c_str(), X_OK) == 0
        && !(has_self && st.st_dev == self.st_dev && st.st_ino == self.st_ino);
}

std::string find_fallback_cli(const char* override_cli, bool has_self, const struct stat& self) {
    if (override_cli != nullptr && override_cli[0] != '\0') {
        return is_executable_other(override_cli, has_self, self) ? override_cli : "";
    }

    if (const char* path_env = std::getenv("PATH")) {
        const std::string_view paths(path_env);
        for (size_t start = 0; start <= paths.size();) {
            const size_t colon = paths.find(':', start);
            const std::string_view entry = paths.substr(start, colon - start);
            const std::string candidate = (entry.empty() ? "." : std::string(entry)) + "/promptdeck";
            if (is_executable_other(candidate, has_self, self)) {
                return candidate;
            }
            if (colon == std::string_view::npos) {
                break;
            }
            start = colon + 1;
        }
    }

#ifdef PROMPTDECK_DEFAULT_CLI
    if (is_executable_other(PROMPTDECK_DEFAULT_CLI, has_self, self)) {
        return PROMPTDECK_DEFAULT_CLI;
    }
#endif
    return "";
}

int exec_fallback(int argc, char* argv[]) {
    struct stat self{};
    const bool has_self = ::stat("/proc/self/exe", &self) == 0;
    const char* override_cli = std::getenv("PROMPTDECK_CLI");
    std::string cli = find_fallback_cli(override_cli, has_self, self);
    if (cli.empty()) {
        if (override_cli != nullptr && override_cli[0] != '\0') {
            std::fprintf(stderr, "promptdeck-launcher: invalid PROMPTDECK_CLI: %s\n", override_cli);
        } else {
            std::fprintf(stderr, "promptdeck-launcher: no fallback promptdeck CLI found\n");
        }
        return 127;
    }

    std::vector<char*> args;
    args.reserve(static_cast<size_t>(argc) + 1);
    args.push_back(cli.data());
    for (int i = 1; i < argc; ++i) {
        args.push_back(argv[i]);
    }
    args.push_back(nullptr);

    ::execv(cli.c_str(), args.data());
    std::fprintf(stderr, "promptdeck-launcher: failed to execute %s: %s\n", cli.c_str(), std::strerror(errno));
    return 126;
}

} // namespace

int main(int argc, char* argv[]) {
    if (argc == 1 && send_show_request(socket_path())) {
        return 0;
    }
    return exec_fallback(argc, argv);
}
