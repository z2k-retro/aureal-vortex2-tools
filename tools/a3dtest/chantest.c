/* chantest: many DirectSound hardware buffers at once, to reach the card's high stream
   DMA channels (Z2k Retro, Aureal Vortex 2 project).

   Reported for the AU8830 A2 and B0: stream (ADB) DMA channels 26 and 27 wrap at a 4 KB
   boundary instead of crossing it, which gives clicks, repeated samples and swapped
   left/right. The real-card traces so far never went above channel 14, so this opens as
   many hardware buffers as the driver allows and keeps them all playing.

   Every buffer plays silence except one at a time (the "solo"), which plays a tone on the
   LEFT channel only, at a frequency of its own (about 400 + 40 * index Hz, set so the
   buffer holds a whole number of cycles and loops without a seam). A solo is: stop the
   buffer, write the tone into it, play it from the start, hold, stop, write silence back,
   play again. So every buffer keeps its channel busy the whole time, and in the trace each
   solo shows as a restart of one channel. On a sound channel without the flaw the tone is
   clean and the right channel stays silent; on a flawed one, clicks, and/or tone on the
   right.

   Passes (each: open buffers until the driver refuses a hardware buffer, up to 40, then
   solo each in turn, then release all):
     A  44.1 kHz stereo 16-bit, 1 s buffers
     B  44.1 kHz stereo 16-bit, a different odd length per buffer (about 0.25 s)
     C  22.05 kHz mono 16-bit, odd lengths
     D  22.05 kHz stereo 8-bit, odd lengths
     S  as B, but static buffers (DSBCAPS_STATIC)
   The odd lengths are there so the buffers do not all start on 4 KB boundaries.
   No buffer falls back to software (that would not use a card channel), except in pass F.

   Pass F runs only when asked for ("chantest.exe F"). It opens 12 stereo buffers the way a
   game does, without insisting on hardware, and logs where each one landed (hw or sw) and
   whether it plays. Every buffer should be heard in its solo.

   About 6 minutes with ~30 buffers per pass. Nothing to do once started; a box appears at
   the end. Logs to CHANTEST.LOG on the first hard disk after C: (the results disk), else C:.
   Arguments: pass letters to run only those (e.g. "chantest.exe B"), default ABCDS. */
#include <windows.h>
#include <mmsystem.h>
#include <dsound.h>

void *memset(void *d, int c, unsigned n) { unsigned char *p = d; while (n--) *p++ = (unsigned char)c; return d; }
void *memcpy(void *d, const void *s, unsigned n) { unsigned char *p = d; const unsigned char *q = s; while (n--) *p++ = *q++; return d; }

#define PI 3.14159265358979323846
static double dsin(double x) {               /* range-reduced Taylor series, |err| < 1e-9 */
    double x2, t, s; int i;
    while (x > PI) x -= 2 * PI;
    while (x < -PI) x += 2 * PI;
    x2 = x * x; t = x; s = x;
    for (i = 1; i < 12; i++) { t *= -x2 / ((2 * i) * (2 * i + 1)); s += t; }
    return s;
}

/* ------------------------------------------------------------------ log */
static HANDLE g_log = INVALID_HANDLE_VALUE;
static LARGE_INTEGER g_qf, g_q0;
static HWND g_wnd;
static char g_line[512];
static int  g_pos;

static long ms_now(void) { LARGE_INTEGER q; QueryPerformanceCounter(&q); return (long)((q.QuadPart - g_q0.QuadPart) * 1000 / g_qf.QuadPart); }
static void L_s(const char *s) { while (*s && g_pos < 500) g_line[g_pos++] = *s++; }
static void L_i(long v) { char b[24]; wsprintfA(b, "%ld", v); L_s(b); }
static void L_x(unsigned long v) { char b[24]; wsprintfA(b, "0x%08lx", v); L_s(b); }
static void L_begin(void) { g_pos = 0; L_s("t="); L_i(ms_now()); L_s(" "); }
static void L_end(void) {
    DWORD w; g_line[g_pos++] = '\r'; g_line[g_pos++] = '\n';
    if (g_log != INVALID_HANDLE_VALUE) { WriteFile(g_log, g_line, g_pos, &w, NULL); FlushFileBuffers(g_log); }
    g_line[g_pos - 2] = 0;
    if (g_wnd) SetWindowTextA(g_wnd, g_line);
}
static void logmsg(const char *s) { L_begin(); L_s(s); L_end(); }

static void open_log(void) {
    char path[] = "D:\\CHANTEST.LOG"; char root[] = "D:\\"; char c;
    for (c = 'D'; c <= 'Z'; c++) {
        root[0] = c;
        if (GetDriveTypeA(root) == DRIVE_FIXED) { path[0] = c; break; }
    }
    if (c > 'Z') path[0] = 'C';
    g_log = CreateFileA(path, GENERIC_WRITE, FILE_SHARE_READ, NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (g_log != INVALID_HANDLE_VALUE) SetFilePointer(g_log, 0, NULL, FILE_END);
}

static void pump(void) { MSG m; while (PeekMessageA(&m, NULL, 0, 0, PM_REMOVE)) { TranslateMessage(&m); DispatchMessageA(&m); } }
static void wait_ms(int ms) { long end = ms_now() + ms; while (ms_now() < end) { pump(); Sleep(10); } }

/* ------------------------------------------------------------------ buffers */
#define MAXBUF 40
#define SOLO_MS 1500

typedef struct {
    LPDIRECTSOUNDBUFFER b;
    DWORD frames, bytes;
    DWORD cycles;          /* whole cycles of the tone in the buffer */
    long  mhz;             /* tone frequency in mHz (cycles * rate / frames) */
} BUF;

typedef struct {
    char  name;
    int   rate, ch, bits, is_static;
    const char *what;
} PASS;

static const PASS passes[] = {
    { 'A', 44100, 2, 16, 0, "44.1 kHz stereo 16-bit, 1 s buffers" },
    { 'B', 44100, 2, 16, 0, "44.1 kHz stereo 16-bit, odd lengths" },
    { 'C', 22050, 1, 16, 0, "22.05 kHz mono 16-bit, odd lengths" },
    { 'D', 22050, 2,  8, 0, "22.05 kHz stereo 8-bit, odd lengths" },
    { 'S', 44100, 2, 16, 1, "44.1 kHz stereo 16-bit, odd lengths, static" },
    { 'F', 44100, 2, 16, 0, "44.1 kHz stereo 16-bit, hardware or software, 12 buffers" },
};

static LPDIRECTSOUND g_ds;
static BUF g_buf[MAXBUF];

static DWORD buf_frames(const PASS *p, int i) {
    if (p->name == 'A') return (DWORD)p->rate;                 /* 1 s */
    if (p->rate == 44100) return 11025 + 147 * (DWORD)i;       /* ~0.25 s, +588 bytes each */
    return 5000 + 331 * (DWORD)i;                              /* ~0.23 s at 22.05 kHz */
}

/* write the buffer: tone on the left (or the only) channel, or silence */
static void fill(const PASS *p, BUF *x, int tone) {
    void *p1, *p2; DWORD n1, n2, i, k; HRESULT hr;
    hr = IDirectSoundBuffer_Lock(x->b, 0, x->bytes, &p1, &n1, &p2, &n2, 0);
    if (FAILED(hr)) { L_begin(); L_s("ERROR lock "); L_x(hr); L_end(); return; }
    if (n1 + (p2 ? n2 : 0) < x->bytes) { L_begin(); L_s("ERROR lock gave "); L_i(n1); L_s("+"); L_i(n2); L_end(); }
    for (i = 0; i < x->frames; i++) {
        double ph = 2 * PI * (double)((unsigned long)((unsigned long long)i * x->cycles % x->frames)) / x->frames;
        int v = tone ? (int)(12000 * dsin(ph)) : 0;
        for (k = 0; k < (DWORD)p->ch; k++) {
            int s = (k == 0) ? v : 0;
            DWORD off = (i * p->ch + k) * (p->bits / 8);
            unsigned char *d = (off < n1) ? (unsigned char *)p1 + off : (unsigned char *)p2 + (off - n1);
            if (off >= n1 && !p2) break;
            if (p->bits == 16) { d[0] = (unsigned char)(s & 0xff); d[1] = (unsigned char)((s >> 8) & 0xff); }
            else d[0] = (unsigned char)(128 + s / 256);
        }
    }
    IDirectSoundBuffer_Unlock(x->b, p1, n1, p2, n2);
}

static int open_buffers(const PASS *p) {
    int i, n = 0; DSBUFFERDESC d; WAVEFORMATEX wf; HRESULT hr;
    memset(&wf, 0, sizeof wf);
    wf.wFormatTag = WAVE_FORMAT_PCM; wf.nChannels = (WORD)p->ch; wf.nSamplesPerSec = p->rate;
    wf.wBitsPerSample = (WORD)p->bits; wf.nBlockAlign = (WORD)(p->ch * p->bits / 8);
    wf.nAvgBytesPerSec = p->rate * wf.nBlockAlign;
    for (i = 0; i < (p->name == 'F' ? 12 : MAXBUF); i++) {
        BUF *x = &g_buf[i];
        double target = 400.0 + 40.0 * i;
        memset(x, 0, sizeof *x);
        x->frames = buf_frames(p, i);
        x->bytes  = x->frames * wf.nBlockAlign;
        x->cycles = (DWORD)(target * x->frames / p->rate + 0.5);
        x->mhz    = (long)((double)x->cycles * p->rate * 1000.0 / x->frames + 0.5);
        memset(&d, 0, sizeof d); d.dwSize = sizeof d;
        d.dwFlags = (p->name == 'F' ? DSBCAPS_GLOBALFOCUS : DSBCAPS_LOCHARDWARE) | DSBCAPS_GETCURRENTPOSITION2 | (p->is_static ? DSBCAPS_STATIC : 0);
        d.dwBufferBytes = x->bytes; d.lpwfxFormat = &wf;
        hr = IDirectSound_CreateSoundBuffer(g_ds, &d, &x->b, NULL);
        if (FAILED(hr)) {
            L_begin(); L_s("OPEN pass="); g_line[g_pos++] = p->name; L_s(" buf="); L_i(i); L_s(" refused hr="); L_x(hr); L_end();
            x->b = NULL; break;
        }
        fill(p, x, 0);
        hr = IDirectSoundBuffer_Play(x->b, 0, 0, DSBPLAY_LOOPING);
        L_begin(); L_s("OPEN pass="); g_line[g_pos++] = p->name; L_s(" buf="); L_i(i); L_s(" frames="); L_i(x->frames);
        L_s(" bytes="); L_i(x->bytes); L_s(" cycles="); L_i(x->cycles); L_s(" mhz="); L_i(x->mhz); L_s(" play_hr="); L_x(hr);
        if (p->name == 'F') {
            DSBCAPS bc; memset(&bc, 0, sizeof bc); bc.dwSize = sizeof bc;
            IDirectSoundBuffer_GetCaps(x->b, &bc);
            L_s((bc.dwFlags & DSBCAPS_LOCHARDWARE) ? " in=hw" : (bc.dwFlags & DSBCAPS_LOCSOFTWARE) ? " in=sw" : " in=?");
        }
        L_end();
        n++;
        wait_ms(150);   /* apart in time, so the trace shows the order channels were taken */
    }
    return n;
}

static void close_buffers(int n) {
    int i;
    for (i = 0; i < n; i++) if (g_buf[i].b) { IDirectSoundBuffer_Stop(g_buf[i].b); IDirectSoundBuffer_Release(g_buf[i].b); g_buf[i].b = NULL; }
}

static void solo(const PASS *p, int i) {
    BUF *x = &g_buf[i]; HRESULT hr;
    IDirectSoundBuffer_Stop(x->b);
    fill(p, x, 1);
    IDirectSoundBuffer_SetCurrentPosition(x->b, 0);
    hr = IDirectSoundBuffer_Play(x->b, 0, 0, DSBPLAY_LOOPING);
    L_begin(); L_s("SOLO pass="); g_line[g_pos++] = p->name; L_s(" buf="); L_i(i); L_s(" mhz="); L_i(x->mhz);
    L_s(" play_hr="); L_x(hr);
    L_s(" bytes="); L_i(x->bytes); L_end();
    wait_ms(SOLO_MS);
    IDirectSoundBuffer_Stop(x->b);
    fill(p, x, 0);
    IDirectSoundBuffer_SetCurrentPosition(x->b, 0);
    IDirectSoundBuffer_Play(x->b, 0, 0, DSBPLAY_LOOPING);
    L_begin(); L_s("UNSOLO pass="); g_line[g_pos++] = p->name; L_s(" buf="); L_i(i); L_end();
    wait_ms(300);
}

static void run_pass(const PASS *p) {
    int n, i;
    L_begin(); L_s("PASS "); g_line[g_pos++] = p->name; L_s(" begin ("); L_s(p->what); L_s(")"); L_end();
    n = open_buffers(p);
    L_begin(); L_s("PASS "); g_line[g_pos++] = p->name; L_s(" buffers="); L_i(n); L_end();
    wait_ms(1000);
    for (i = 0; i < n; i++) solo(p, i);
    close_buffers(n);
    L_begin(); L_s("PASS "); g_line[g_pos++] = p->name; L_s(" end"); L_end();
    wait_ms(1500);
}

typedef HRESULT (WINAPI *PDSCREATE)(LPCGUID, LPDIRECTSOUND *, LPUNKNOWN);

void entry(void) {
    char *cmd = GetCommandLineA(), want[8]; int nw = 0, i, k; HMODULE dll; PDSCREATE create; HRESULT hr;
    DSCAPS caps; SYSTEMTIME st;
    QueryPerformanceFrequency(&g_qf); QueryPerformanceCounter(&g_q0);
    CreateMutexA(NULL, TRUE, "chantest-running");
    if (GetLastError() == ERROR_ALREADY_EXISTS) {
        MessageBoxA(NULL, "chantest is already running; it shows a box when it finishes.", "chantest", MB_OK);
        ExitProcess(0);
    }
    g_wnd = CreateWindowExA(0, "STATIC", "chantest", WS_OVERLAPPEDWINDOW | WS_VISIBLE, 40, 40, 720, 90, NULL, NULL, GetModuleHandleA(NULL), NULL);
    open_log();
    GetLocalTime(&st);
    L_begin(); L_s("chantest start; guest local time ");
    L_i(st.wHour); L_s(":"); L_i(st.wMinute); L_s(":"); L_i(st.wSecond); L_s("."); L_i(st.wMilliseconds); L_end();

    /* arguments: pass letters (skip the program name, quoted or not) */
    if (*cmd == '"') { cmd++; while (*cmd && *cmd != '"') cmd++; if (*cmd) cmd++; }
    else while (*cmd && *cmd != ' ') cmd++;
    for (; *cmd && nw < 7; cmd++) {
        char c = *cmd; if (c >= 'a' && c <= 'z') c -= 32;
        for (k = 0; k < (int)(sizeof passes / sizeof passes[0]); k++) if (passes[k].name == c) want[nw++] = c;
    }

    dll = LoadLibraryA("dsound.dll");
    create = dll ? (PDSCREATE)GetProcAddress(dll, "DirectSoundCreate") : NULL;
    if (!create) { logmsg("ERROR dsound.dll / DirectSoundCreate not found"); goto done; }
    hr = create(NULL, &g_ds, NULL);
    if (FAILED(hr)) { L_begin(); L_s("ERROR DirectSoundCreate "); L_x(hr); L_end(); goto done; }
    hr = IDirectSound_SetCooperativeLevel(g_ds, g_wnd, DSSCL_PRIORITY);
    L_begin(); L_s("cooperative level hr="); L_x(hr); L_end();
    memset(&caps, 0, sizeof caps); caps.dwSize = sizeof caps;
    hr = IDirectSound_GetCaps(g_ds, &caps);
    L_begin(); L_s("caps hr="); L_x(hr); L_s(" flags="); L_x(caps.dwFlags);
    L_s(" hw_all max="); L_i(caps.dwMaxHwMixingAllBuffers); L_s(" free="); L_i(caps.dwFreeHwMixingAllBuffers);
    L_s(" hw_static max="); L_i(caps.dwMaxHwMixingStaticBuffers); L_s(" hw_stream max="); L_i(caps.dwMaxHwMixingStreamingBuffers);
    L_s(" hw_3d max="); L_i(caps.dwMaxHw3DAllBuffers); L_end();

    for (k = 0; k < (int)(sizeof passes / sizeof passes[0]); k++) {
        int run = nw == 0 && passes[k].name != 'F';
        for (i = 0; i < nw; i++) if (want[i] == passes[k].name) run = 1;
        if (run) run_pass(&passes[k]);
    }
    IDirectSound_Release(g_ds);
done:
    logmsg("chantest end");
    if (g_log != INVALID_HANDLE_VALUE) CloseHandle(g_log);
    MessageBoxA(NULL, "chantest finished", "chantest", MB_OK);
    ExitProcess(0);
}
