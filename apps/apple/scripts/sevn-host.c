#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int resolve_under(const char *macos_dir, const char *relative, char *out, size_t out_len) {
    char joined[PATH_MAX];
    int wrote = snprintf(joined, sizeof joined, "%s/%s", macos_dir, relative);
    if (wrote < 0 || (size_t)wrote >= sizeof joined) {
        fprintf(stderr, "sevn-host: path too long\n");
        return -1;
    }
    if (realpath(joined, out) == NULL || strlen(out) >= out_len) {
        perror(relative);
        return -1;
    }
    return 0;
}

static int make_dir(const char *path) {
    if (mkdir(path, 0700) == 0 || errno == EEXIST) {
        return 0;
    }
    perror(path);
    return -1;
}

int main(int argc, char **argv) {
    char exe[PATH_MAX];
    uint32_t size = (uint32_t)sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0) {
        fprintf(stderr, "sevn-host: executable path too long\n");
        return 1;
    }
    char resolved[PATH_MAX];
    if (realpath(exe, resolved) == NULL) {
        perror("sevn-host");
        return 1;
    }
    char dirbuf[PATH_MAX];
    snprintf(dirbuf, sizeof dirbuf, "%s", resolved);
    char *macos = dirname(dirbuf);

    char python[PATH_MAX];
    char site[PATH_MAX];
    char link_binary[PATH_MAX];
    if (resolve_under(macos, "../Resources/python/bin/python3.13", python, sizeof python) != 0 ||
        resolve_under(macos, "../Resources/site", site, sizeof site) != 0 ||
        resolve_under(macos, "sevn-link", link_binary, sizeof link_binary) != 0) {
        return 1;
    }

    const char *home_env = getenv("SEVN_HOME");
    const char *user_home = getenv("HOME");
    char home[PATH_MAX];
    if (home_env != NULL && home_env[0] != '\0') {
        snprintf(home, sizeof home, "%s", home_env);
    } else if (user_home != NULL) {
        snprintf(home, sizeof home, "%s/Library/Application Support/sevn", user_home);
    } else {
        fprintf(stderr, "sevn-host: HOME is not set\n");
        return 1;
    }

    /* D12: host stdout/stderr go to ~/Library/Logs/sevn (or $SEVN_HOME/logs in tests). */
    char log_dir[PATH_MAX];
    if (home_env != NULL && home_env[0] != '\0') {
        make_dir(home);
        snprintf(log_dir, sizeof log_dir, "%s/logs", home);
    } else if (user_home != NULL) {
        char logs_parent[PATH_MAX];
        snprintf(logs_parent, sizeof logs_parent, "%s/Library/Logs", user_home);
        make_dir(logs_parent);
        snprintf(log_dir, sizeof log_dir, "%s/Library/Logs/sevn", user_home);
    } else {
        snprintf(log_dir, sizeof log_dir, "/tmp/sevn-logs");
    }
    make_dir(log_dir);
    char out_path[PATH_MAX];
    char err_path[PATH_MAX];
    snprintf(out_path, sizeof out_path, "%s/host.out.log", log_dir);
    snprintf(err_path, sizeof err_path, "%s/host.err.log", log_dir);
    freopen(out_path, "a", stdout);
    freopen(err_path, "a", stderr);

    if (setenv("PYTHONPATH", site, 1) != 0 || setenv("PYTHONNOUSERSITE", "1", 1) != 0 ||
        setenv("PYTHONDONTWRITEBYTECODE", "1", 1) != 0) {
        perror("sevn-host");
        return 1;
    }
    if (setenv("SEVN_HOME", home, 1) != 0 ||
        setenv("SEVN_LINK__BINARY", link_binary, 1) != 0) {
        perror("sevn-host");
        return 1;
    }

    char *args[256];
    int index = 0;
    args[index++] = python;
    args[index++] = "-m";
    args[index++] = "sevn";
    args[index++] = "serve";
    args[index++] = "--home";
    args[index++] = home;
    for (int i = 1; i < argc && index < 254; i++) {
        args[index++] = argv[i];
    }
    args[index] = (char *)NULL;
    execv(python, args);
    perror("sevn-host");
    return 1;
}
