/* hlwatch - run a game and log how it ends (Z2k Retro)
 *
 * A minimal debugger for Windows 2000/XP: logs every DLL the game loads and from where, its
 * debug text, its exceptions (registers, code, call stack) and who calls ExitProcess or
 * TerminateProcess. For crashes to desktop that Dr Watson does not record.
 *
 *   hlwatch [-newapi] [-exe PATH] [game options]
 *
 * -newapi   hide the game's own a3dapi.dll for this run, so that it gets the driver's
 * -exe      the game [C:\SIERRA\Half-Life\hl.exe]
 *
 * The log is HLWATCH.LOG (HLWATCH2.LOG with -newapi), on the drive that holds CHANTEST.LOG,
 * or else on C:.
 *
 * i686-w64-mingw32-gcc -O2 -s -static -o hlwatch.exe hlwatch.c -lpsapi
 */
#define PSAPI_VERSION 1          /* psapi.dll, as on XP */
#include <windows.h>
#include <io.h>
#include <psapi.h>
#include <stdio.h>
#include <string.h>
#include <stdarg.h>

static FILE *lf; static DWORD t0; static HANDLE proc;
static void say(const char *f, ...)
{
    char s[2048]; va_list a;
    va_start(a, f); _vsnprintf(s, sizeof s - 1, f, a); va_end(a); s[sizeof s - 1] = 0;
    fprintf(lf, "%8.3f %s\n", (GetTickCount() - t0) / 1000.0, s); fflush(lf); FlushFileBuffers((HANDLE)_get_osfhandle(_fileno(lf)));
    printf("%s\n", s);
}
#define NM 400
static struct { DWORD base, size; char name[MAX_PATH]; } mod[NM]; static int nmod;
static struct { DWORD id; HANDLE h; } thr[200]; static int nthr;

static DWORD rd(DWORD a, void *p, DWORD n) { SIZE_T g = 0; ReadProcessMemory(proc, (void *)a, p, n, &g); return g; }
static const char *where(DWORD a)
{
    static char s[4][MAX_PATH + 20]; static int k; int i; char *o = s[k++ & 3];
    for (i = 0; i < nmod; i++) if (mod[i].size && a >= mod[i].base && a - mod[i].base < mod[i].size) {
        char *b = strrchr(mod[i].name, '\\');
        sprintf(o, "%s+%05lx", b ? b + 1 : mod[i].name, a - mod[i].base); return o;
    }
    strcpy(o, "?"); return o;
}
static int inmod(DWORD a) { return strcmp(where(a), "?") != 0; }
static void addmod(DWORD base, HANDLE file, const char *what)
{
    char nm[MAX_PATH] = "?"; DWORD pe = 0, sz = 0, i;
    rd(base + 0x3c, &pe, 4); rd(base + pe + 0x50, &sz, 4);
    if (file) {
        HANDLE m = CreateFileMappingA(file, 0, PAGE_READONLY, 0, 1, 0); void *v = m ? MapViewOfFile(m, FILE_MAP_READ, 0, 0, 1) : 0;
        if (v) { GetMappedFileNameA(GetCurrentProcess(), v, nm, sizeof nm); UnmapViewOfFile(v); }
        if (m) CloseHandle(m);
    }
    for (i = 0; i < (DWORD)nmod; i++) if (!mod[i].size) break;
    if (i == (DWORD)nmod) { if (nmod == NM) return; nmod++; }
    mod[i].base = base; mod[i].size = sz; strcpy(mod[i].name, nm);
    say("%s %08lx %6lx %s", what, base, sz, nm);
}
static void stack(DWORD tid, int full)
{
    CONTEXT c; HANDLE h = 0; int i, n = 0; static DWORD st[4096]; DWORD g, k, bp; unsigned char code[48];
    for (i = 0; i < nthr; i++) if (thr[i].id == tid) h = thr[i].h;
    if (!h) return;
    memset(&c, 0, sizeof c); c.ContextFlags = CONTEXT_FULL;
    if (!GetThreadContext(h, &c)) return;
    say("  eip=%08lx (%s) esp=%08lx ebp=%08lx flags=%08lx", c.Eip, where(c.Eip), c.Esp, c.Ebp, c.EFlags);
    say("  eax=%08lx ebx=%08lx ecx=%08lx edx=%08lx esi=%08lx edi=%08lx", c.Eax, c.Ebx, c.Ecx, c.Edx, c.Esi, c.Edi);
    memset(code, 0, sizeof code);
    if (rd(c.Eip - 16, code, 48) == 48) {
        char s[160]; int p = 0;
        for (i = 0; i < 48; i++) p += sprintf(s + p, "%s%02x", i == 16 ? " | " : " ", code[i]);
        say("  code%s", s);
    }
    bp = c.Ebp;
    for (i = 0; i < 24; i++) { DWORD f[2]; if (rd(bp, f, 8) != 8 || f[0] <= bp) break; say("  frame %08lx ret %08lx %s", bp, f[1], where(f[1])); bp = f[0]; }
    for (g = sizeof st; g >= 64; g /= 2) if (rd(c.Esp, st, g) == g) break;
    if (g < 64) return;
    for (k = 0; k < g / 4 && n < (full ? 60 : 16); k++) if (inmod(st[k])) {    /* return addresses: just after a call */
        unsigned char b[7];
        if (rd(st[k] - 7, b, 7) == 7 && (b[2] == 0xe8 || (b[1] == 0xff && (b[2] & 0x38) == 0x10) || (b[5] == 0xff && (b[6] & 0x38) == 0x10)
            || (b[4] == 0xff && (b[5] & 0x38) == 0x10) || (b[3] == 0xff && (b[4] & 0x38) == 0x10) || (b[0] == 0xff && (b[1] & 0x38) == 0x10)))
            { say("  [esp+%04lx] %08lx %s", k * 4, st[k], where(st[k])); n++; }
    }
    if (full) for (k = 0; k < 64 && k < g / 4; k += 8)
        say("  %08lx: %08lx %08lx %08lx %08lx %08lx %08lx %08lx %08lx", c.Esp + k * 4, st[k], st[k+1], st[k+2], st[k+3], st[k+4], st[k+5], st[k+6], st[k+7]);
}
static struct { const char *n; DWORD a; unsigned char old; } bp[2] = { { "ExitProcess" }, { "TerminateProcess" } };
static void setbp(void)
{
    int i; unsigned char cc = 0xcc; SIZE_T g; DWORD p;
    for (i = 0; i < 2; i++) {     /* kernel32 sits at the same address in every process */
        bp[i].a = (DWORD)GetProcAddress(GetModuleHandleA("kernel32.dll"), bp[i].n);
        if (!bp[i].a || rd(bp[i].a, &bp[i].old, 1) != 1) { bp[i].a = 0; continue; }
        VirtualProtectEx(proc, (void *)bp[i].a, 1, PAGE_EXECUTE_READWRITE, &p);
        WriteProcessMemory(proc, (void *)bp[i].a, &cc, 1, &g); FlushInstructionCache(proc, (void *)bp[i].a, 1);
    }
}
int main(int ac, char **av)
{
    char exe[MAX_PATH] = "C:\\SIERRA\\Half-Life\\hl.exe", dir[MAX_PATH], cmd[2048], api[MAX_PATH], hid[MAX_PATH], lp[MAX_PATH] = "", *q;
    int i, newapi = 0, first = 1, run = 1, nex = 0, hidden = 0; STARTUPINFOA si; PROCESS_INFORMATION pi; DWORD root = 0;
    cmd[0] = 0;
    for (i = 1; i < ac; i++) {
        if (!strcmp(av[i], "-newapi")) newapi = 1;
        else if (!strcmp(av[i], "-exe") && i + 1 < ac) { strncpy(exe, av[++i], MAX_PATH - 1); }
        else if (strlen(cmd) + strlen(av[i]) + 2 < 1024) { strcat(cmd, " "); strcat(cmd, av[i]); }
    }
    for (i = 'D'; i <= 'H' && !lp[0]; i++) {
        char t[32]; sprintf(t, "%c:\\", i); if (GetDriveTypeA(t) == DRIVE_CDROM) continue;
        sprintf(t, "%c:\\CHANTEST.LOG", i);
        if (GetFileAttributesA(t) != INVALID_FILE_ATTRIBUTES) sprintf(lp, "%c:\\HLWATCH%s.LOG", i, newapi ? "2" : "");
    }
    if (!lp[0]) sprintf(lp, "C:\\HLWATCH%s.LOG", newapi ? "2" : "");
    SetErrorMode(SEM_FAILCRITICALERRORS);
    if (!(lf = fopen(lp, "w"))) { printf("cannot write %s\n", lp); system("pause"); return 1; }
    printf("logging to %s\n", lp);
    t0 = GetTickCount(); strcpy(dir, exe); q = strrchr(dir, '\\'); if (q) *q = 0; else strcpy(dir, ".");
    sprintf(api, "%s\\a3dapi.dll", dir); sprintf(hid, "%s\\a3dapi.hid", dir);
    if (GetFileAttributesA(api) == INVALID_FILE_ATTRIBUTES && GetFileAttributesA(hid) != INVALID_FILE_ATTRIBUTES) MoveFileA(hid, api);
    if (newapi) { hidden = MoveFileA(api, hid); say("game's a3dapi.dll hidden: %s", hidden ? "yes" : "NO"); }
    { char t[2048]; sprintf(t, "\"%s\"%s", exe, cmd); strcpy(cmd, t); }
    say("starting %s", cmd);
    SetEnvironmentVariableA("_NO_DEBUG_HEAP", "1");   /* keep the normal heap under a debugger */
    memset(&si, 0, sizeof si); si.cb = sizeof si;
    if (!CreateProcessA(exe, cmd, 0, 0, 0, DEBUG_ONLY_THIS_PROCESS, 0, dir, &si, &pi)) { say("could not start: error %lu", GetLastError()); run = 0; }
    else { proc = pi.hProcess; root = pi.dwProcessId; }
    while (run) {
        DEBUG_EVENT e; DWORD cont = DBG_CONTINUE;
        if (!WaitForDebugEvent(&e, INFINITE)) break;
        switch (e.dwDebugEventCode) {
        case CREATE_PROCESS_DEBUG_EVENT:
            thr[nthr].id = e.dwThreadId; thr[nthr++].h = e.u.CreateProcessInfo.hThread;
            addmod((DWORD)e.u.CreateProcessInfo.lpBaseOfImage, e.u.CreateProcessInfo.hFile, "exe "); if (e.u.CreateProcessInfo.hFile) CloseHandle(e.u.CreateProcessInfo.hFile); break;
        case CREATE_THREAD_DEBUG_EVENT:
            for (i = 0; i < nthr; i++) if (!thr[i].id) break;
            if (i < 200) { if (i == nthr) nthr++; thr[i].id = e.dwThreadId; thr[i].h = e.u.CreateThread.hThread; }
            say("thread %lx starts at %08lx %s", e.dwThreadId, (DWORD)e.u.CreateThread.lpStartAddress, where((DWORD)e.u.CreateThread.lpStartAddress)); break;
        case EXIT_THREAD_DEBUG_EVENT:
            say("thread %lx ends, code %lx", e.dwThreadId, e.u.ExitThread.dwExitCode);
            for (i = 0; i < nthr; i++) if (thr[i].id == e.dwThreadId) thr[i].id = 0;
            break;
        case LOAD_DLL_DEBUG_EVENT: addmod((DWORD)e.u.LoadDll.lpBaseOfDll, e.u.LoadDll.hFile, "load"); if (e.u.LoadDll.hFile) CloseHandle(e.u.LoadDll.hFile); break;
        case UNLOAD_DLL_DEBUG_EVENT:
            say("free %08lx %s", (DWORD)e.u.UnloadDll.lpBaseOfDll, where((DWORD)e.u.UnloadDll.lpBaseOfDll));
            for (i = 0; i < nmod; i++) if (mod[i].base == (DWORD)e.u.UnloadDll.lpBaseOfDll) mod[i].size = 0;
            break;
        case OUTPUT_DEBUG_STRING_EVENT: {
            char s[512]; DWORD n = e.u.DebugString.nDebugStringLength, k; if (n > 511) n = 511;
            memset(s, 0, sizeof s); rd((DWORD)e.u.DebugString.lpDebugStringData, s, n);
            for (k = 0; s[k]; k++) if (s[k] == '\n' || s[k] == '\r') s[k] = ' ';
            say("text: %s", s); break; }
        case EXCEPTION_DEBUG_EVENT: {
            EXCEPTION_RECORD *r = &e.u.Exception.ExceptionRecord; DWORD a = (DWORD)r->ExceptionAddress; int hit = 0;
            if (r->ExceptionCode == EXCEPTION_BREAKPOINT) {
                if (first) { first = 0; setbp(); break; }
                for (i = 0; i < 2; i++) if (bp[i].a && a == bp[i].a) {
                    CONTEXT c; SIZE_T g; int j; hit = 1; c.ContextFlags = CONTEXT_FULL;
                    WriteProcessMemory(proc, (void *)a, &bp[i].old, 1, &g); FlushInstructionCache(proc, (void *)a, 1);
                    for (j = 0; j < nthr; j++) if (thr[j].id == e.dwThreadId) { GetThreadContext(thr[j].h, &c); c.Eip = a; SetThreadContext(thr[j].h, &c); }
                    say("*** the game calls %s (thread %lx)", bp[i].n, e.dwThreadId); stack(e.dwThreadId, 1); bp[i].a = 0;
                }
                if (hit) break;
            }
            cont = DBG_EXCEPTION_NOT_HANDLED;
            if (++nex <= 200 || !e.u.Exception.dwFirstChance) {
                say("%s exception %08lx at %08lx %s, thread %lx%s", e.u.Exception.dwFirstChance ? "first-chance" : "*** UNHANDLED", r->ExceptionCode, a, where(a), e.dwThreadId, nex == 200 ? " (no more first-chance ones logged)" : "");
                if (r->ExceptionCode == EXCEPTION_ACCESS_VIOLATION && r->NumberParameters >= 2) say("  %s address %08lx", r->ExceptionInformation[0] ? "writing" : "reading", (DWORD)r->ExceptionInformation[1]);
                stack(e.dwThreadId, r->ExceptionCode >= 0xc0000000 || !e.u.Exception.dwFirstChance);
            }
            break; }
        case EXIT_PROCESS_DEBUG_EVENT:
            say("the game has ended, exit code %08lx", e.u.ExitProcess.dwExitCode); if (e.dwProcessId == root) run = 0; break;
        }
        ContinueDebugEvent(e.dwProcessId, e.dwThreadId, cont);
    }
    if (hidden) { for (i = 0; i < 20 && !MoveFileA(hid, api); i++) Sleep(200); say("game's a3dapi.dll put back: %s", i < 20 ? "yes" : "NO, rename a3dapi.hid by hand"); }
    fclose(lf); printf("\nSaved %s\n", lp); system("pause"); return 0;
}
