/*
 * nulz-j2534-x86: Out-of-process 32-bit SAE J2534-1 (04.04) PassThru bridge.
 *
 * Allows a 64-bit host process to drive 32-bit Windows PassThru DLLs over
 * binary length-prefixed stdin/stdout RPC. Built strictly as an x86 (32-bit)
 * Win32 executable with zero external runtime dependencies beyond kernel32.
 *
 * Frame format (all integers little-endian):
 *   Request:  [u32 payload_len] [u8 opcode] [args...]
 *   Response: [u32 payload_len] [i32 status] [outputs...]
 */

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#else
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#endif

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_RPC_FRAME_LEN (64u * 1024u)
#define MAX_J2534_DATA_LEN 4128u
/* 8 * (24 + 4128) + 8 = 33224 bytes, strictly below MAX_RPC_FRAME_LEN. */
#define MAX_BATCH_MSGS 8u
#define MAX_SCONFIG_PARAMS 64u
#define MAX_SBYTE_ARRAY_LEN 256u

/* RPC opcodes (must stay in lockstep with nulz/transport/j2534.py). */
#define OP_PING              0x00u
#define OP_LOAD_DLL          0x01u
#define OP_OPEN              0x02u
#define OP_CLOSE             0x03u
#define OP_CONNECT           0x04u
#define OP_DISCONNECT        0x05u
#define OP_READ_MSGS         0x06u
#define OP_WRITE_MSGS        0x07u
#define OP_START_MSG_FILTER  0x08u
#define OP_STOP_MSG_FILTER   0x09u
#define OP_IOCTL             0x0Au
#define OP_GET_LAST_ERROR    0x0Bu
#define OP_SHUTDOWN          0x0Fu

/* Bridge-level negative status codes (distinct from non-negative J2534 statuses). */
#define BRIDGE_ERR_PROTOCOL   (-1)
#define BRIDGE_ERR_LOAD_DLL   (-2)
#define BRIDGE_ERR_NO_DLL     (-3)
#define BRIDGE_ERR_BAD_EXPORT (-4)
#define BRIDGE_ERR_UNSUP_OP   (-5)

/* SAE J2534-1 IOCTL IDs */
#define J2534_IOCTL_GET_CONFIG                    0x01u
#define J2534_IOCTL_SET_CONFIG                    0x02u
#define J2534_IOCTL_READ_VBATT                    0x03u
#define J2534_IOCTL_FIVE_BAUD_INIT                0x04u
#define J2534_IOCTL_FAST_INIT                     0x05u
#define J2534_IOCTL_CLEAR_TX_BUFFER               0x07u
#define J2534_IOCTL_CLEAR_RX_BUFFER               0x08u
#define J2534_IOCTL_CLEAR_PERIODIC_MSGS           0x09u
#define J2534_IOCTL_CLEAR_MSG_FILTERS             0x0Au
#define J2534_IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE  0x0Bu
#define J2534_IOCTL_READ_PROG_VOLTAGE             0x0Eu

/* SAE J2534-1 (04.04) ABI structures (32-bit unsigned long fields). */
typedef struct {
    uint32_t ProtocolID;
    uint32_t RxStatus;
    uint32_t TxFlags;
    uint32_t Timestamp;
    uint32_t DataSize;
    uint32_t ExtraDataIndex;
    uint8_t  Data[MAX_J2534_DATA_LEN];
} J2534_MSG;

typedef struct {
    uint32_t Parameter;
    uint32_t Value;
} J2534_SCONFIG;

typedef struct {
    uint32_t       NumOfParams;
    J2534_SCONFIG *ConfigPtr;
} J2534_SCONFIG_LIST;

typedef struct {
    uint32_t NumOfBytes;
    uint8_t *BytePtr;
} J2534_SBYTE_ARRAY;

#ifdef _WIN32
#define J2534_CALL __stdcall
#else
#define J2534_CALL
#endif

typedef long (J2534_CALL *PFN_PassThruOpen)(void *pName, uint32_t *pDeviceID);
typedef long (J2534_CALL *PFN_PassThruClose)(uint32_t DeviceID);
typedef long (J2534_CALL *PFN_PassThruConnect)(
    uint32_t DeviceID, uint32_t ProtocolID, uint32_t Flags, uint32_t BaudRate, uint32_t *pChannelID
);
typedef long (J2534_CALL *PFN_PassThruDisconnect)(uint32_t ChannelID);
typedef long (J2534_CALL *PFN_PassThruReadMsgs)(
    uint32_t ChannelID, J2534_MSG *pMsg, uint32_t *pNumMsgs, uint32_t Timeout
);
typedef long (J2534_CALL *PFN_PassThruWriteMsgs)(
    uint32_t ChannelID, J2534_MSG *pMsg, uint32_t *pNumMsgs, uint32_t Timeout
);
typedef long (J2534_CALL *PFN_PassThruStartMsgFilter)(
    uint32_t ChannelID, uint32_t FilterType,
    J2534_MSG *pMaskMsg, J2534_MSG *pPatternMsg, J2534_MSG *pFlowControlMsg,
    uint32_t *pFilterID
);
typedef long (J2534_CALL *PFN_PassThruStopMsgFilter)(uint32_t ChannelID, uint32_t FilterID);
typedef long (J2534_CALL *PFN_PassThruIoctl)(
    uint32_t ChannelID, uint32_t IoctlID, void *pInput, void *pOutput
);
typedef long (J2534_CALL *PFN_PassThruGetLastError)(char *pErrorDescription);

typedef struct {
#ifdef _WIN32
    HMODULE module;
#else
    void   *module;
#endif
    PFN_PassThruOpen           PassThruOpen;
    PFN_PassThruClose          PassThruClose;
    PFN_PassThruConnect        PassThruConnect;
    PFN_PassThruDisconnect     PassThruDisconnect;
    PFN_PassThruReadMsgs       PassThruReadMsgs;
    PFN_PassThruWriteMsgs      PassThruWriteMsgs;
    PFN_PassThruStartMsgFilter PassThruStartMsgFilter;
    PFN_PassThruStopMsgFilter  PassThruStopMsgFilter;
    PFN_PassThruIoctl          PassThruIoctl;
    PFN_PassThruGetLastError   PassThruGetLastError;
} J2534Api;

static J2534Api  g_api;
static int       g_rpc_in_fd = -1;
static int       g_rpc_out_fd = -1;
static uint8_t   g_req_buf[MAX_RPC_FRAME_LEN];
static uint8_t   g_resp_frame[4u + MAX_RPC_FRAME_LEN];
static J2534_MSG g_msg_buf[MAX_BATCH_MSGS];

/* --- Little-endian cursor helpers --- */

typedef struct {
    const uint8_t *data;
    size_t         len;
    size_t         pos;
} Reader;

typedef struct {
    uint8_t *data;
    size_t   cap;
    size_t   pos;
    int      overflow;
} Writer;

static int rd_u8(Reader *r, uint8_t *out) {
    if (r->len - r->pos < 1u) return 0;
    *out = r->data[r->pos++];
    return 1;
}

static int rd_u32(Reader *r, uint32_t *out) {
    if (r->len - r->pos < 4u) return 0;
    const uint8_t *p = r->data + r->pos;
    *out = (uint32_t)p[0]
         | ((uint32_t)p[1] << 8)
         | ((uint32_t)p[2] << 16)
         | ((uint32_t)p[3] << 24);
    r->pos += 4u;
    return 1;
}

static int rd_bytes(Reader *r, void *dst, size_t n) {
    if (n > r->len - r->pos) return 0;
    if (n > 0u) memcpy(dst, r->data + r->pos, n);
    r->pos += n;
    return 1;
}

static int rd_msg(Reader *r, J2534_MSG *m) {
    memset(m, 0, sizeof(*m));
    if (!rd_u32(r, &m->ProtocolID)) return 0;
    if (!rd_u32(r, &m->RxStatus)) return 0;
    if (!rd_u32(r, &m->TxFlags)) return 0;
    if (!rd_u32(r, &m->Timestamp)) return 0;
    if (!rd_u32(r, &m->ExtraDataIndex)) return 0;
    if (!rd_u32(r, &m->DataSize)) return 0;
    if (m->DataSize > MAX_J2534_DATA_LEN) return 0;
    return rd_bytes(r, m->Data, m->DataSize);
}

static void wr_init(Writer *w, uint8_t *buf, size_t cap) {
    w->data = buf;
    w->cap = cap;
    w->pos = 0u;
    w->overflow = 0;
}

static void wr_u32(Writer *w, uint32_t v) {
    if (w->overflow || w->cap - w->pos < 4u) {
        w->overflow = 1;
        return;
    }
    w->data[w->pos++] = (uint8_t)(v & 0xFFu);
    w->data[w->pos++] = (uint8_t)((v >> 8) & 0xFFu);
    w->data[w->pos++] = (uint8_t)((v >> 16) & 0xFFu);
    w->data[w->pos++] = (uint8_t)((v >> 24) & 0xFFu);
}

static void wr_i32(Writer *w, int32_t v) {
    wr_u32(w, (uint32_t)v);
}

static void wr_bytes(Writer *w, const void *src, size_t n) {
    if (w->overflow || n > w->cap - w->pos) {
        w->overflow = 1;
        return;
    }
    if (n > 0u) memcpy(w->data + w->pos, src, n);
    w->pos += n;
}

static void wr_str(Writer *w, const char *s) {
    size_t n = s ? strlen(s) : 0u;
    wr_u32(w, (uint32_t)n);
    wr_bytes(w, s, n);
}

static void wr_msg(Writer *w, const J2534_MSG *m) {
    uint32_t sz = m->DataSize <= MAX_J2534_DATA_LEN ? m->DataSize : MAX_J2534_DATA_LEN;
    wr_u32(w, m->ProtocolID);
    wr_u32(w, m->RxStatus);
    wr_u32(w, m->TxFlags);
    wr_u32(w, m->Timestamp);
    wr_u32(w, m->ExtraDataIndex);
    wr_u32(w, sz);
    wr_bytes(w, m->Data, sz);
}

/* --- Reliable binary pipe I/O on isolated FDs --- */

static int read_exact(void *buf, size_t n) {
    uint8_t *p = (uint8_t *)buf;
    size_t done = 0u;
    while (done < n) {
#ifdef _WIN32
        int got = _read(g_rpc_in_fd, p + done, (unsigned int)(n - done));
        if (got <= 0) return 0;
        done += (size_t)got;
#else
        ssize_t got = read(g_rpc_in_fd, p + done, n - done);
        if (got < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        if (got == 0) return 0;
        done += (size_t)got;
#endif
    }
    return 1;
}

static int write_exact(const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t done = 0u;
    while (done < n) {
#ifdef _WIN32
        int put = _write(g_rpc_out_fd, p + done, (unsigned int)(n - done));
        if (put <= 0) return 0;
        done += (size_t)put;
#else
        ssize_t put = write(g_rpc_out_fd, p + done, n - done);
        if (put < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        if (put == 0) return 0;
        done += (size_t)put;
#endif
    }
    return 1;
}

static int setup_isolated_rpc_fds(void) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    g_rpc_in_fd = _dup(_fileno(stdin));
    g_rpc_out_fd = _dup(_fileno(stdout));
    if (g_rpc_in_fd < 0 || g_rpc_out_fd < 0) {
        return 0;
    }
    _setmode(g_rpc_in_fd, _O_BINARY);
    _setmode(g_rpc_out_fd, _O_BINARY);
    /* Redirect fd 1 (stdout) to NUL so stray printf() calls inside vendor DLLs
     * can never corrupt the binary RPC stream. */
    int nul_fd = _open("NUL", _O_WRONLY);
    if (nul_fd >= 0) {
        (void)_dup2(nul_fd, _fileno(stdout));
        _close(nul_fd);
    }
    return 1;
#else
    g_rpc_in_fd = dup(STDIN_FILENO);
    g_rpc_out_fd = dup(STDOUT_FILENO);
    if (g_rpc_in_fd < 0 || g_rpc_out_fd < 0) {
        return 0;
    }
    int nul_fd = open("/dev/null", O_WRONLY);
    if (nul_fd >= 0) {
        (void)dup2(nul_fd, STDOUT_FILENO);
        close(nul_fd);
    }
    return 1;
#endif
}

static void close_rpc_fds(void) {
#ifdef _WIN32
    if (g_rpc_in_fd >= 0) {
        _close(g_rpc_in_fd);
        g_rpc_in_fd = -1;
    }
    if (g_rpc_out_fd >= 0) {
        _close(g_rpc_out_fd);
        g_rpc_out_fd = -1;
    }
#else
    if (g_rpc_in_fd >= 0) {
        close(g_rpc_in_fd);
        g_rpc_in_fd = -1;
    }
    if (g_rpc_out_fd >= 0) {
        close(g_rpc_out_fd);
        g_rpc_out_fd = -1;
    }
#endif
}

static int send_response(const Writer *w) {
    if (w->overflow || w->pos > MAX_RPC_FRAME_LEN) {
        uint8_t err_frame[8];
        uint32_t plen = 4u;
        uint32_t st = (uint32_t)(int32_t)BRIDGE_ERR_PROTOCOL;
        err_frame[0] = (uint8_t)(plen & 0xFFu);
        err_frame[1] = (uint8_t)((plen >> 8) & 0xFFu);
        err_frame[2] = (uint8_t)((plen >> 16) & 0xFFu);
        err_frame[3] = (uint8_t)((plen >> 24) & 0xFFu);
        err_frame[4] = (uint8_t)(st & 0xFFu);
        err_frame[5] = (uint8_t)((st >> 8) & 0xFFu);
        err_frame[6] = (uint8_t)((st >> 16) & 0xFFu);
        err_frame[7] = (uint8_t)((st >> 24) & 0xFFu);
        return write_exact(err_frame, sizeof(err_frame));
    }
    uint32_t plen = (uint32_t)w->pos;
    g_resp_frame[0] = (uint8_t)(plen & 0xFFu);
    g_resp_frame[1] = (uint8_t)((plen >> 8) & 0xFFu);
    g_resp_frame[2] = (uint8_t)((plen >> 16) & 0xFFu);
    g_resp_frame[3] = (uint8_t)((plen >> 24) & 0xFFu);
    return write_exact(g_resp_frame, 4u + w->pos);
}

/* --- DLL loader --- */

static void unload_dll(void) {
#ifdef _WIN32
    if (g_api.module != NULL) {
        FreeLibrary(g_api.module);
    }
#endif
    memset(&g_api, 0, sizeof(g_api));
}

static int load_dll_utf8(const char *path_utf8, char *err_out, size_t err_cap) {
    unload_dll();
#ifndef _WIN32
    (void)path_utf8;
    snprintf(err_out, err_cap, "J2534 PassThru DLL loading requires Windows (win32)");
    return BRIDGE_ERR_LOAD_DLL;
#else
    int wlen = MultiByteToWideChar(CP_UTF8, 0, path_utf8, -1, NULL, 0);
    if (wlen <= 0 || wlen > 4096) {
        snprintf(err_out, err_cap, "invalid UTF-8 DLL path");
        return BRIDGE_ERR_LOAD_DLL;
    }
    wchar_t *wpath = (wchar_t *)malloc((size_t)wlen * sizeof(wchar_t));
    if (!wpath) {
        snprintf(err_out, err_cap, "out of memory allocating DLL path");
        return BRIDGE_ERR_LOAD_DLL;
    }
    MultiByteToWideChar(CP_UTF8, 0, path_utf8, -1, wpath, wlen);

    /* Normalize to an absolute backslash path so LOAD_WITH_ALTERED_SEARCH_PATH
     * reliably resolves sibling DLLs even when the caller passes forward slashes. */
    wchar_t full_path[4096];
    DWORD full_len = GetFullPathNameW(wpath, (DWORD)(sizeof(full_path) / sizeof(full_path[0])), full_path, NULL);
    const wchar_t *load_target = (full_len > 0u && full_len < (DWORD)(sizeof(full_path) / sizeof(full_path[0])))
        ? full_path
        : wpath;

    HMODULE mod = LoadLibraryExW(load_target, NULL, LOAD_WITH_ALTERED_SEARCH_PATH);
    if (mod == NULL) {
        mod = LoadLibraryW(load_target);
    }
    free(wpath);

    if (mod == NULL) {
        DWORD win_err = GetLastError();
        snprintf(err_out, err_cap, "LoadLibraryW failed (Win32 error %lu)", (unsigned long)win_err);
        return BRIDGE_ERR_LOAD_DLL;
    }

    g_api.module = mod;
    g_api.PassThruOpen = (PFN_PassThruOpen)GetProcAddress(mod, "PassThruOpen");
    g_api.PassThruClose = (PFN_PassThruClose)GetProcAddress(mod, "PassThruClose");
    g_api.PassThruConnect = (PFN_PassThruConnect)GetProcAddress(mod, "PassThruConnect");
    g_api.PassThruDisconnect = (PFN_PassThruDisconnect)GetProcAddress(mod, "PassThruDisconnect");
    g_api.PassThruReadMsgs = (PFN_PassThruReadMsgs)GetProcAddress(mod, "PassThruReadMsgs");
    g_api.PassThruWriteMsgs = (PFN_PassThruWriteMsgs)GetProcAddress(mod, "PassThruWriteMsgs");
    g_api.PassThruStartMsgFilter = (PFN_PassThruStartMsgFilter)GetProcAddress(mod, "PassThruStartMsgFilter");
    g_api.PassThruStopMsgFilter = (PFN_PassThruStopMsgFilter)GetProcAddress(mod, "PassThruStopMsgFilter");
    g_api.PassThruIoctl = (PFN_PassThruIoctl)GetProcAddress(mod, "PassThruIoctl");
    g_api.PassThruGetLastError = (PFN_PassThruGetLastError)GetProcAddress(mod, "PassThruGetLastError");

    if (!g_api.PassThruOpen || !g_api.PassThruClose || !g_api.PassThruConnect ||
        !g_api.PassThruDisconnect || !g_api.PassThruReadMsgs || !g_api.PassThruWriteMsgs ||
        !g_api.PassThruStartMsgFilter || !g_api.PassThruStopMsgFilter || !g_api.PassThruIoctl) {
        unload_dll();
        snprintf(err_out, err_cap, "DLL is missing required SAE J2534-1 PassThru exports");
        return BRIDGE_ERR_BAD_EXPORT;
    }
    return 0;
#endif
}

/* --- RPC dispatch --- */

static void handle_request(const uint8_t *req, size_t req_len, Writer *w, int *should_exit) {
    Reader r;
    r.data = req;
    r.len = req_len;
    r.pos = 0u;

    uint8_t op = 0u;
    if (!rd_u8(&r, &op)) {
        wr_i32(w, BRIDGE_ERR_PROTOCOL);
        wr_str(w, "empty request");
        return;
    }

    if (op == OP_PING) {
        wr_i32(w, 0);
        wr_u32(w, (uint32_t)(sizeof(void *) * 8u));
        return;
    }

    if (op == OP_SHUTDOWN) {
        unload_dll();
        wr_i32(w, 0);
        *should_exit = 1;
        return;
    }

    if (op == OP_LOAD_DLL) {
        uint32_t path_len = 0u;
        if (!rd_u32(&r, &path_len) || path_len == 0u || path_len > 4096u) {
            wr_i32(w, BRIDGE_ERR_PROTOCOL);
            wr_str(w, "invalid DLL path length");
            return;
        }
        char path_buf[4097];
        if (!rd_bytes(&r, path_buf, path_len)) {
            wr_i32(w, BRIDGE_ERR_PROTOCOL);
            wr_str(w, "truncated DLL path");
            return;
        }
        path_buf[path_len] = '\0';
        char err_msg[256];
        err_msg[0] = '\0';
        int rc = load_dll_utf8(path_buf, err_msg, sizeof(err_msg));
        wr_i32(w, (int32_t)rc);
        if (rc != 0) {
            wr_str(w, err_msg);
        }
        return;
    }

    if (g_api.module == NULL) {
        wr_i32(w, BRIDGE_ERR_NO_DLL);
        wr_str(w, "no J2534 DLL loaded");
        return;
    }

    switch (op) {
        case OP_OPEN: {
            uint8_t has_name = 0u;
            uint32_t name_len = 0u;
            char name_buf[512];
            void *name_ptr = NULL;
            if (!rd_u8(&r, &has_name)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (has_name) {
                if (!rd_u32(&r, &name_len) || name_len >= sizeof(name_buf) ||
                    !rd_bytes(&r, name_buf, name_len)) {
                    wr_i32(w, BRIDGE_ERR_PROTOCOL);
                    return;
                }
                name_buf[name_len] = '\0';
                name_ptr = name_buf;
            }
            uint32_t dev_id = 0u;
            long st = g_api.PassThruOpen(name_ptr, &dev_id);
            wr_i32(w, (int32_t)st);
            wr_u32(w, dev_id);
            return;
        }

        case OP_CLOSE: {
            uint32_t dev_id = 0u;
            if (!rd_u32(&r, &dev_id)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            long st = g_api.PassThruClose(dev_id);
            wr_i32(w, (int32_t)st);
            return;
        }

        case OP_CONNECT: {
            uint32_t dev_id = 0u, proto = 0u, flags = 0u, baud = 0u, ch_id = 0u;
            if (!rd_u32(&r, &dev_id) || !rd_u32(&r, &proto) ||
                !rd_u32(&r, &flags) || !rd_u32(&r, &baud)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            long st = g_api.PassThruConnect(dev_id, proto, flags, baud, &ch_id);
            wr_i32(w, (int32_t)st);
            wr_u32(w, ch_id);
            return;
        }

        case OP_DISCONNECT: {
            uint32_t ch_id = 0u;
            if (!rd_u32(&r, &ch_id)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            long st = g_api.PassThruDisconnect(ch_id);
            wr_i32(w, (int32_t)st);
            return;
        }

        case OP_READ_MSGS: {
            uint32_t ch_id = 0u, max_msgs = 0u, timeout_ms = 0u;
            if (!rd_u32(&r, &ch_id) || !rd_u32(&r, &max_msgs) || !rd_u32(&r, &timeout_ms)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (max_msgs == 0u || max_msgs > MAX_BATCH_MSGS) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            memset(g_msg_buf, 0, (size_t)max_msgs * sizeof(J2534_MSG));
            uint32_t count = max_msgs;
            long st = g_api.PassThruReadMsgs(ch_id, g_msg_buf, &count, timeout_ms);
            if (count > max_msgs) count = max_msgs;
            wr_i32(w, (int32_t)st);
            wr_u32(w, count);
            for (uint32_t i = 0u; i < count; ++i) {
                wr_msg(w, &g_msg_buf[i]);
            }
            return;
        }

        case OP_WRITE_MSGS: {
            uint32_t ch_id = 0u, timeout_ms = 0u, num_msgs = 0u;
            if (!rd_u32(&r, &ch_id) || !rd_u32(&r, &timeout_ms) || !rd_u32(&r, &num_msgs)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (num_msgs == 0u || num_msgs > MAX_BATCH_MSGS) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            for (uint32_t i = 0u; i < num_msgs; ++i) {
                if (!rd_msg(&r, &g_msg_buf[i])) {
                    wr_i32(w, BRIDGE_ERR_PROTOCOL);
                    return;
                }
            }
            uint32_t count = num_msgs;
            long st = g_api.PassThruWriteMsgs(ch_id, g_msg_buf, &count, timeout_ms);
            wr_i32(w, (int32_t)st);
            wr_u32(w, count);
            return;
        }

        case OP_START_MSG_FILTER: {
            uint32_t ch_id = 0u, ftype = 0u, fid = 0u;
            uint8_t has_mask = 0u, has_pat = 0u, has_fc = 0u;
            J2534_MSG mask_m, pat_m, fc_m;
            if (!rd_u32(&r, &ch_id) || !rd_u32(&r, &ftype)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (!rd_u8(&r, &has_mask) || (has_mask && !rd_msg(&r, &mask_m))) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (!rd_u8(&r, &has_pat) || (has_pat && !rd_msg(&r, &pat_m))) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (!rd_u8(&r, &has_fc) || (has_fc && !rd_msg(&r, &fc_m))) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            long st = g_api.PassThruStartMsgFilter(
                ch_id, ftype,
                has_mask ? &mask_m : NULL,
                has_pat ? &pat_m : NULL,
                has_fc ? &fc_m : NULL,
                &fid
            );
            wr_i32(w, (int32_t)st);
            wr_u32(w, fid);
            return;
        }

        case OP_STOP_MSG_FILTER: {
            uint32_t ch_id = 0u, fid = 0u;
            if (!rd_u32(&r, &ch_id) || !rd_u32(&r, &fid)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            long st = g_api.PassThruStopMsgFilter(ch_id, fid);
            wr_i32(w, (int32_t)st);
            return;
        }

        case OP_IOCTL: {
            uint32_t ch_id = 0u, ioctl_id = 0u;
            if (!rd_u32(&r, &ch_id) || !rd_u32(&r, &ioctl_id)) {
                wr_i32(w, BRIDGE_ERR_PROTOCOL);
                return;
            }
            if (ioctl_id == J2534_IOCTL_GET_CONFIG || ioctl_id == J2534_IOCTL_SET_CONFIG) {
                uint32_t n = 0u;
                if (!rd_u32(&r, &n) || n > MAX_SCONFIG_PARAMS) {
                    wr_i32(w, BRIDGE_ERR_PROTOCOL);
                    return;
                }
                J2534_SCONFIG items[MAX_SCONFIG_PARAMS];
                for (uint32_t i = 0u; i < n; ++i) {
                    if (!rd_u32(&r, &items[i].Parameter) || !rd_u32(&r, &items[i].Value)) {
                        wr_i32(w, BRIDGE_ERR_PROTOCOL);
                        return;
                    }
                }
                J2534_SCONFIG_LIST list;
                list.NumOfParams = n;
                list.ConfigPtr = n > 0u ? items : NULL;
                long st = g_api.PassThruIoctl(ch_id, ioctl_id, &list, NULL);
                wr_i32(w, (int32_t)st);
                if (ioctl_id == J2534_IOCTL_GET_CONFIG) {
                    wr_u32(w, n);
                    for (uint32_t i = 0u; i < n; ++i) {
                        wr_u32(w, items[i].Parameter);
                        wr_u32(w, items[i].Value);
                    }
                }
                return;
            }
            if (ioctl_id == J2534_IOCTL_READ_VBATT || ioctl_id == J2534_IOCTL_READ_PROG_VOLTAGE) {
                uint32_t mv = 0u;
                long st = g_api.PassThruIoctl(ch_id, ioctl_id, NULL, &mv);
                wr_i32(w, (int32_t)st);
                wr_u32(w, mv);
                return;
            }
            if (ioctl_id == J2534_IOCTL_FIVE_BAUD_INIT) {
                uint32_t in_len = 0u;
                uint32_t out_cap = 2u;
                uint8_t in_bytes[MAX_SBYTE_ARRAY_LEN];
                uint8_t out_bytes[MAX_SBYTE_ARRAY_LEN];
                memset(out_bytes, 0, sizeof(out_bytes));
                if (!rd_u32(&r, &in_len) || in_len > MAX_SBYTE_ARRAY_LEN ||
                    !rd_bytes(&r, in_bytes, in_len)) {
                    wr_i32(w, BRIDGE_ERR_PROTOCOL);
                    return;
                }
                if (r.len - r.pos >= 4u) {
                    (void)rd_u32(&r, &out_cap);
                    if (out_cap == 0u || out_cap > MAX_SBYTE_ARRAY_LEN) {
                        out_cap = MAX_SBYTE_ARRAY_LEN;
                    }
                }
                J2534_SBYTE_ARRAY in_arr;
                in_arr.NumOfBytes = in_len;
                in_arr.BytePtr = in_len > 0u ? in_bytes : NULL;
                J2534_SBYTE_ARRAY out_arr;
                out_arr.NumOfBytes = out_cap;
                out_arr.BytePtr = out_bytes;
                long st = g_api.PassThruIoctl(ch_id, ioctl_id, &in_arr, &out_arr);
                uint32_t out_len = out_arr.NumOfBytes <= out_cap
                    ? out_arr.NumOfBytes
                    : out_cap;
                wr_i32(w, (int32_t)st);
                wr_u32(w, out_len);
                wr_bytes(w, out_bytes, out_len);
                return;
            }
            if (ioctl_id == J2534_IOCTL_FAST_INIT) {
                J2534_MSG tx_m;
                J2534_MSG rx_m;
                memset(&rx_m, 0, sizeof(rx_m));
                if (!rd_msg(&r, &tx_m)) {
                    wr_i32(w, BRIDGE_ERR_PROTOCOL);
                    return;
                }
                rx_m.ProtocolID = tx_m.ProtocolID;
                long st = g_api.PassThruIoctl(ch_id, ioctl_id, &tx_m, &rx_m);
                wr_i32(w, (int32_t)st);
                wr_msg(w, &rx_m);
                return;
            }
            /* Simple buffer/filter clear and other NULL-parameter IOCTLs. */
            if (ioctl_id == J2534_IOCTL_CLEAR_TX_BUFFER ||
                ioctl_id == J2534_IOCTL_CLEAR_RX_BUFFER ||
                ioctl_id == J2534_IOCTL_CLEAR_PERIODIC_MSGS ||
                ioctl_id == J2534_IOCTL_CLEAR_MSG_FILTERS ||
                ioctl_id == J2534_IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE) {
                long st = g_api.PassThruIoctl(ch_id, ioctl_id, NULL, NULL);
                wr_i32(w, (int32_t)st);
                return;
            }
            wr_i32(w, BRIDGE_ERR_UNSUP_OP);
            wr_str(w, "unsupported J2534 IOCTL");
            return;
        }

        case OP_GET_LAST_ERROR: {
            char err_buf[256];
            memset(err_buf, 0, sizeof(err_buf));
            long st = 0;
            if (g_api.PassThruGetLastError != NULL) {
                st = g_api.PassThruGetLastError(err_buf);
            }
            err_buf[sizeof(err_buf) - 1u] = '\0';
            wr_i32(w, (int32_t)st);
            wr_str(w, err_buf);
            return;
        }

        default:
            wr_i32(w, BRIDGE_ERR_UNSUP_OP);
            wr_str(w, "unknown RPC opcode");
            return;
    }
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--ping") == 0) {
        printf("nulz-j2534-bridge arch=%u-bit\n", (unsigned)(sizeof(void *) * 8u));
        return 0;
    }

    if (!setup_isolated_rpc_fds()) {
        return 1;
    }

    memset(&g_api, 0, sizeof(g_api));

    for (;;) {
        uint8_t len_hdr[4];
        if (!read_exact(len_hdr, 4u)) {
            break; /* EOF on stdin -> parent closed cleanly */
        }
        uint32_t req_len = (uint32_t)len_hdr[0]
                         | ((uint32_t)len_hdr[1] << 8)
                         | ((uint32_t)len_hdr[2] << 16)
                         | ((uint32_t)len_hdr[3] << 24);
        if (req_len == 0u || req_len > MAX_RPC_FRAME_LEN) {
            break;
        }
        if (!read_exact(g_req_buf, req_len)) {
            break;
        }
        Writer w;
        wr_init(&w, g_resp_frame + 4u, MAX_RPC_FRAME_LEN);
        int should_exit = 0;
        handle_request(g_req_buf, req_len, &w, &should_exit);
        if (!send_response(&w)) {
            break;
        }
        if (should_exit) {
            break;
        }
    }

    unload_dll();
    close_rpc_fds();
    return 0;
}
