#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <poll.h>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

#ifndef PROMPTDECK_DEFAULT_CLI
#error "PROMPTDECK_DEFAULT_CLI must be defined"
#endif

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
        // On Linux AF_UNIX, EAGAIN means the backlog is full rather than an async connect.
        if (errno != EINPROGRESS) {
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

int exec_fallback(int argc, char* argv[]) {
    std::string cli = PROMPTDECK_DEFAULT_CLI;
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
