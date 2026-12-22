/*
 * Recordian native macOS Mach-O launcher.
 *
 * Loads libpython dynamically via dlopen() and starts the Python entry module
 * in-process using the CPython 3.10+ PyConfig API. Running Python inside this
 * Mach-O binary keeps NSBundle.mainBundle(), Activity Monitor, and macOS TCC
 * permissions (Accessibility / Input Monitoring / Microphone) stably attributed
 * to /Applications/Recordian.app (com.zz8011.recordian) across Python edits.
 *
 * Build on macOS (without linking -lpython so libpython path stays configurable):
 *   clang -O2 -Wall -Wextra -Werror -I"$(python -c 'import sysconfig; print(sysconfig.get_path("include"))')" \
 *       -o Recordian.app/Contents/MacOS/Recordian \
 *       native/macos-launcher/recordian_launcher.c -ldl
 */

#include <Python.h>
#include <dlfcn.h>
#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

#define MAX_RUNTIME_JSON_BYTES (64 * 1024)
#define DEFAULT_ENTRY_MODULE "recordian.macos.cli"
#define DEFAULT_ENTRY_COMMAND "app"

typedef void (*fn_PyConfig_InitPythonConfig)(PyConfig *);
typedef void (*fn_PyConfig_Clear)(PyConfig *);
typedef PyStatus (*fn_PyConfig_SetBytesString)(PyConfig *, wchar_t **, const char *);
typedef PyStatus (*fn_PyConfig_SetBytesArgv)(PyConfig *, Py_ssize_t, char *const *);
typedef PyStatus (*fn_Py_InitializeFromConfig)(const PyConfig *);
typedef int (*fn_Py_RunMain)(void);
typedef int (*fn_PyStatus_Exception)(PyStatus);
typedef void (*fn_Py_ExitStatusException)(PyStatus);

typedef struct {
    char libpython[PATH_MAX];
    char venv_python[PATH_MAX];
    char working_dir[PATH_MAX];
    char entry_module[256];
    char entry_command[128];
} RuntimeConfig;

static int is_json_space(char c) {
    return c == ' ' || c == '\t' || c == '\r' || c == '\n';
}

/*
 * Minimal flat-JSON string extractor for Contents/Resources/runtime.json.
 * Extracts the string value for a top-level key without third-party dependencies.
 * Returns 1 if found, 0 if absent, -1 on malformed input or buffer overflow.
 */
static int json_get_string(const char *json, const char *key, char *out, size_t out_size) {
    char needle[128];
    int nlen = snprintf(needle, sizeof(needle), "\"%s\"", key);
    if (nlen <= 0 || (size_t)nlen >= sizeof(needle)) {
        return -1;
    }

    const char *p = json;
    while ((p = strstr(p, needle)) != NULL) {
        p += nlen;
        while (*p && is_json_space(*p)) {
            p++;
        }
        if (*p != ':') {
            continue;
        }
        p++;
        while (*p && is_json_space(*p)) {
            p++;
        }
        if (*p != '"') {
            return -1;
        }
        p++;

        size_t i = 0;
        while (*p && *p != '"') {
            char ch = *p++;
            if (ch == '\\') {
                if (!*p) {
                    return -1;
                }
                char esc = *p++;
                switch (esc) {
                    case '"': ch = '"'; break;
                    case '\\': ch = '\\'; break;
                    case '/': ch = '/'; break;
                    case 'n': ch = '\n'; break;
                    case 'r': ch = '\r'; break;
                    case 't': ch = '\t'; break;
                    default: return -1;
                }
            }
            if (i + 1 >= out_size) {
                return -1;
            }
            out[i++] = ch;
        }
        if (*p != '"') {
            return -1;
        }
        out[i] = '\0';
        return 1;
    }
    return 0;
}

#ifdef RECORDIAN_ALLOW_ENV_OVERRIDE
static void apply_env_override(const char *env_name, char *out, size_t out_size) {
    const char *val = getenv(env_name);
    if (val && val[0] != '\0') {
        size_t len = strlen(val);
        if (len < out_size) {
            memcpy(out, val, len + 1);
        }
    }
}
#endif

static int resolve_executable_path(char *out, size_t out_size) {
    char raw[PATH_MAX];
#ifdef __APPLE__
    uint32_t size = (uint32_t)sizeof(raw);
    if (_NSGetExecutablePath(raw, &size) != 0) {
        fprintf(stderr, "Recordian launcher: _NSGetExecutablePath failed\n");
        return -1;
    }
#else
    ssize_t n = readlink("/proc/self/exe", raw, sizeof(raw) - 1);
    if (n < 0 || (size_t)n >= sizeof(raw)) {
        fprintf(stderr, "Recordian launcher: readlink(/proc/self/exe) failed: %s\n", strerror(errno));
        return -1;
    }
    raw[n] = '\0';
#endif
    char resolved[PATH_MAX];
    if (realpath(raw, resolved) == NULL) {
        fprintf(stderr, "Recordian launcher: realpath(%s) failed: %s\n", raw, strerror(errno));
        return -1;
    }
    size_t len = strlen(resolved);
    if (len >= out_size) {
        return -1;
    }
    memcpy(out, resolved, len + 1);
    return 0;
}

static int resolve_bundle_root(const char *exe_path, char *out, size_t out_size) {
    char buf[PATH_MAX];
    size_t len = strlen(exe_path);
    if (len >= sizeof(buf)) {
        return -1;
    }
    memcpy(buf, exe_path, len + 1);

    /* <Bundle>.app/Contents/MacOS/Recordian -> <Bundle>.app */
    for (int i = 0; i < 3; i++) {
        char *dir = dirname(buf);
        char tmp[PATH_MAX];
        size_t dlen = strlen(dir);
        if (dlen >= sizeof(tmp)) {
            return -1;
        }
        memcpy(tmp, dir, dlen + 1);
        memcpy(buf, tmp, dlen + 1);
    }
    len = strlen(buf);
    if (len >= out_size) {
        return -1;
    }
    memcpy(out, buf, len + 1);
    return 0;
}

static int load_runtime_config(const char *bundle_root, RuntimeConfig *cfg) {
    memset(cfg, 0, sizeof(*cfg));
    snprintf(cfg->entry_module, sizeof(cfg->entry_module), "%s", DEFAULT_ENTRY_MODULE);
    snprintf(cfg->entry_command, sizeof(cfg->entry_command), "%s", DEFAULT_ENTRY_COMMAND);

    char config_path[PATH_MAX];
    int n = snprintf(config_path, sizeof(config_path), "%s/Contents/Resources/runtime.json", bundle_root);
    if (n <= 0 || (size_t)n >= sizeof(config_path)) {
        fprintf(stderr, "Recordian launcher: runtime.json path overflow\n");
        return -1;
    }

    int loaded_from_bundle = 0;
    FILE *fp = fopen(config_path, "rb");
    if (fp != NULL) {
        char *buf = (char *)calloc(1, MAX_RUNTIME_JSON_BYTES + 1);
        if (buf == NULL) {
            fclose(fp);
            fprintf(stderr, "Recordian launcher: out of memory reading runtime.json\n");
            return -1;
        }
        size_t read_len = fread(buf, 1, MAX_RUNTIME_JSON_BYTES, fp);
        int extra = fgetc(fp);
        int read_err = ferror(fp);
        fclose(fp);
        if (read_err || extra != EOF || read_len == 0) {
            free(buf);
            fprintf(stderr, "Recordian launcher: invalid runtime.json at %s\n", config_path);
            return -1;
        }
        buf[read_len] = '\0';

        if (json_get_string(buf, "libpython", cfg->libpython, sizeof(cfg->libpython)) < 0 ||
            json_get_string(buf, "venv_python", cfg->venv_python, sizeof(cfg->venv_python)) < 0 ||
            json_get_string(buf, "working_dir", cfg->working_dir, sizeof(cfg->working_dir)) < 0 ||
            json_get_string(buf, "entry_module", cfg->entry_module, sizeof(cfg->entry_module)) < 0 ||
            json_get_string(buf, "entry_command", cfg->entry_command, sizeof(cfg->entry_command)) < 0) {
            free(buf);
            fprintf(stderr, "Recordian launcher: malformed field in %s\n", config_path);
            return -1;
        }
        free(buf);
        loaded_from_bundle = 1;
    }

#ifdef RECORDIAN_ALLOW_ENV_OVERRIDE
    /* Debug-only override hook; production builds never allow untrusted env hijacking. */
    apply_env_override("RECORDIAN_LIBPYTHON", cfg->libpython, sizeof(cfg->libpython));
    apply_env_override("RECORDIAN_VENV_PYTHON", cfg->venv_python, sizeof(cfg->venv_python));
    apply_env_override("RECORDIAN_WORKDIR", cfg->working_dir, sizeof(cfg->working_dir));
    apply_env_override("RECORDIAN_ENTRY_MODULE", cfg->entry_module, sizeof(cfg->entry_module));
    apply_env_override("RECORDIAN_ENTRY_COMMAND", cfg->entry_command, sizeof(cfg->entry_command));
#else
    if (!loaded_from_bundle) {
        fprintf(stderr, "Recordian launcher: missing sealed runtime.json at %s\n", config_path);
        return -1;
    }
#endif

    if (cfg->libpython[0] == '\0' || cfg->venv_python[0] == '\0') {
        fprintf(
            stderr,
            "Recordian launcher: missing libpython or venv_python in %s\n",
            config_path
        );
        return -1;
    }
    return 0;
}

/*
 * LaunchServices / Finder launches provide PATH=/usr/bin:/bin:/usr/sbin:/sbin, which
 * hides Homebrew binaries (ffmpeg, osascript companions, ...). Deterministically merge
 * the absolute standard + Homebrew directories into PATH before Python starts so
 * shutil.which("ffmpeg") works identically for GUI and terminal launches.
 *
 * The inherited PATH is copied segment-by-segment, keeping ONLY non-empty absolute
 * entries: empty segments (leading/trailing/double ':') would be read as the current
 * working directory by POSIX execvp/shutil.which and let a stray ./ffmpeg win, and
 * relative segments are caller-controlled. A separator ':' is written only when
 * `used > 0`, so the result never starts with ':' and never contains '::'.
 */
static void ensure_homebrew_path(void) {
    static const char *wanted[] = {
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    };
    const char *existing = getenv("PATH");
    char merged[PATH_MAX * 2];
    size_t used = 0;
    int overflow = 0;

    if (existing != NULL) {
        const char *cursor = existing;
        while (*cursor != '\0' && !overflow) {
            const char *end = strchr(cursor, ':');
            size_t elen = end ? (size_t)(end - cursor) : strlen(cursor);
            /* Keep only non-empty absolute segments; drop empties and anything relative. */
            if (elen > 0 && cursor[0] == '/') {
                /* De-duplicate against segments already copied into merged. */
                const char *scan = merged;
                int duplicate = 0;
                while (!duplicate && scan < merged + used) {
                    const char *send = memchr(scan, ':', (size_t)(merged + used - scan));
                    size_t slen = send ? (size_t)(send - scan) : (size_t)(merged + used - scan);
                    if (slen == elen && memcmp(scan, cursor, elen) == 0) {
                        duplicate = 1;
                    }
                    scan = send ? send + 1 : merged + used;
                }
                if (!duplicate) {
                    size_t sep = used > 0 ? 1 : 0;
                    if (used + sep + elen >= sizeof(merged)) {
                        overflow = 1;
                        break;
                    }
                    if (sep) {
                        merged[used++] = ':';
                    }
                    memcpy(merged + used, cursor, elen);
                    used += elen;
                }
            }
            cursor = end ? end + 1 : existing + strlen(existing);
        }
    }

    if (overflow) {
        /* Inherited PATH unusable: fall back to the safe absolute baseline. */
        setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", 1);
        return;
    }

    for (size_t i = 0; i < sizeof(wanted) / sizeof(wanted[0]); i++) {
        const char *dir = wanted[i];
        size_t dlen = strlen(dir);
        /* Skip when the directory is already a PATH entry (prefix, infix or exact). */
        const char *cursor = merged;
        int present = 0;
        while (!present && cursor < merged + used) {
            const char *end = memchr(cursor, ':', (size_t)(merged + used - cursor));
            size_t elen = end ? (size_t)(end - cursor) : (size_t)(merged + used - cursor);
            if (elen == dlen && memcmp(cursor, dir, dlen) == 0) {
                present = 1;
            }
            cursor = end ? end + 1 : merged + used;
        }
        if (present) {
            continue;
        }
        /* used == 0 here means merged has no trailing ':'; write one only when non-empty. */
        if (used + (used > 0 ? 1 : 0) + dlen >= sizeof(merged)) {
            setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", 1);
            return;
        }
        if (used > 0) {
            merged[used++] = ':';
        }
        memcpy(merged + used, dir, dlen);
        used += dlen;
    }

    if (used == 0) {
        /* No inherited PATH at all: safe absolute baseline. */
        setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", 1);
        return;
    }
    merged[used] = '\0';
    setenv("PATH", merged, 1);
}

static void *require_symbol(void *handle, const char *symbol) {
    dlerror();
    void *sym = dlsym(handle, symbol);
    const char *err = dlerror();
    if (err != NULL || sym == NULL) {
        fprintf(stderr, "Recordian launcher: missing symbol %s in libpython: %s\n", symbol, err ? err : "NULL");
        return NULL;
    }
    return sym;
}

int main(int argc, char *argv[]) {
    ensure_homebrew_path();

    char exe_path[PATH_MAX];
    char bundle_root[PATH_MAX];
    if (resolve_executable_path(exe_path, sizeof(exe_path)) != 0 ||
        resolve_bundle_root(exe_path, bundle_root, sizeof(bundle_root)) != 0) {
        return 1;
    }

    RuntimeConfig cfg;
    if (load_runtime_config(bundle_root, &cfg) != 0) {
        return 1;
    }

    setenv("RECORDIAN_APP_BUNDLE", bundle_root, 1);
    setenv("PYTHONUNBUFFERED", "1", 0);

    if (cfg.working_dir[0] != '\0') {
        if (chdir(cfg.working_dir) != 0) {
            fprintf(
                stderr,
                "Recordian launcher: warning: chdir(%s) failed: %s\n",
                cfg.working_dir,
                strerror(errno)
            );
        }
    }

    void *libpy = dlopen(cfg.libpython, RTLD_NOW | RTLD_GLOBAL);
    if (libpy == NULL) {
        fprintf(stderr, "Recordian launcher: dlopen(%s) failed: %s\n", cfg.libpython, dlerror());
        return 1;
    }

    fn_PyConfig_InitPythonConfig p_init_cfg =
        (fn_PyConfig_InitPythonConfig)require_symbol(libpy, "PyConfig_InitPythonConfig");
    fn_PyConfig_Clear p_clear_cfg =
        (fn_PyConfig_Clear)require_symbol(libpy, "PyConfig_Clear");
    fn_PyConfig_SetBytesString p_set_bytes_str =
        (fn_PyConfig_SetBytesString)require_symbol(libpy, "PyConfig_SetBytesString");
    fn_PyConfig_SetBytesArgv p_set_bytes_argv =
        (fn_PyConfig_SetBytesArgv)require_symbol(libpy, "PyConfig_SetBytesArgv");
    fn_Py_InitializeFromConfig p_init_from_cfg =
        (fn_Py_InitializeFromConfig)require_symbol(libpy, "Py_InitializeFromConfig");
    fn_Py_RunMain p_run_main =
        (fn_Py_RunMain)require_symbol(libpy, "Py_RunMain");
    fn_PyStatus_Exception p_status_exc =
        (fn_PyStatus_Exception)require_symbol(libpy, "PyStatus_Exception");
    fn_Py_ExitStatusException p_exit_status_exc =
        (fn_Py_ExitStatusException)require_symbol(libpy, "Py_ExitStatusException");

    if (!p_init_cfg || !p_clear_cfg || !p_set_bytes_str || !p_set_bytes_argv ||
        !p_init_from_cfg || !p_run_main || !p_status_exc || !p_exit_status_exc) {
        return 1;
    }

    /* Filter out LaunchServices -psn_* arguments before passing argv to Python. */
    int max_py_argc = argc + 2;
    char **py_argv = (char **)calloc((size_t)max_py_argc, sizeof(char *));
    if (py_argv == NULL) {
        fprintf(stderr, "Recordian launcher: out of memory building argv\n");
        return 1;
    }

    int py_argc = 0;
    py_argv[py_argc++] = cfg.venv_python;

    int has_user_args = 0;
    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn_", 5) == 0) {
            continue;
        }
        has_user_args = 1;
        py_argv[py_argc++] = argv[i];
    }
    if (!has_user_args && cfg.entry_command[0] != '\0') {
        py_argv[py_argc++] = cfg.entry_command;
    }

    PyConfig config;
    p_init_cfg(&config);
    config.parse_argv = 0;
    /* Block PYTHONPATH / PYTHONHOME / PYTHONSTARTUP injection into TCC-trusted process. */
    config.use_environment = 0;

    /*
     * Setting program_name to .venv/bin/python enables PEP 405 pyvenv.cfg discovery
     * while the process itself remains /Applications/Recordian.app/Contents/MacOS/Recordian.
     */
    PyStatus status = p_set_bytes_str(&config, &config.program_name, cfg.venv_python);
    if (p_status_exc(status)) {
        free(py_argv);
        p_exit_status_exc(status);
    }

    status = p_set_bytes_str(&config, &config.run_module, cfg.entry_module);
    if (p_status_exc(status)) {
        free(py_argv);
        p_exit_status_exc(status);
    }

    status = p_set_bytes_argv(&config, py_argc, py_argv);
    if (p_status_exc(status)) {
        free(py_argv);
        p_exit_status_exc(status);
    }

    status = p_init_from_cfg(&config);
    p_clear_cfg(&config);
    free(py_argv);

    if (p_status_exc(status)) {
        p_exit_status_exc(status);
    }

    return p_run_main();
}
