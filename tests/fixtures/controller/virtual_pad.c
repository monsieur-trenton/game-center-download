/* Test-only SDL controller. No kernel device or physical input is generated. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <unistd.h>

static int attached;
static void *pad;
static const char *state_path;

static void *pump(void *unused) {
    int (*axis)(void *, int, int16_t) = dlsym(RTLD_NEXT, "SDL_JoystickSetVirtualAxis");
    int (*button)(void *, int, uint8_t) = dlsym(RTLD_NEXT, "SDL_JoystickSetVirtualButton");
    int (*hat)(void *, int, uint8_t) = dlsym(RTLD_NEXT, "SDL_JoystickSetVirtualHat");
    while (1) {
        unsigned char data[28];
        int fd = open(state_path, O_RDONLY | O_NOFOLLOW);
        ssize_t n = fd < 0 ? -1 : read(fd, data, sizeof(data));
        if (fd >= 0) close(fd);
        if (n == sizeof(data)) {
            for (int i = 0; i < 6; i++) {
                int16_t value = (int16_t)(data[i * 2] | (data[i * 2 + 1] << 8));
                axis(pad, i, value);
            }
            for (int i = 0; i < 15; i++) button(pad, i, data[12 + i]);
            hat(pad, 0, data[27]);
        }
        usleep(20000);
    }
    return NULL;
}

static void attach(void) {
    state_path = getenv("GAME_ROOM_VIRTUAL_PAD_STATE");
    if (!state_path || __sync_lock_test_and_set(&attached, 1)) return;
    int (*add)(int, int, int, int) = dlsym(RTLD_NEXT, "SDL_JoystickAttachVirtual");
    void *(*open_pad)(int) = dlsym(RTLD_NEXT, "SDL_JoystickOpen");
    if (!add || !open_pad) return;
    int index = add(1, 6, 15, 1);
    if (index < 0 || !(pad = open_pad(index))) return;
    pthread_t thread;
    pthread_create(&thread, NULL, pump, NULL);
    pthread_detach(thread);
}

int SDL_Init(uint32_t flags) {
    int (*original)(uint32_t) = dlsym(RTLD_NEXT, "SDL_Init");
    int result = original(flags);
    if (!result && (flags & (0x200 | 0x2000))) attach();
    return result;
}

int SDL_InitSubSystem(uint32_t flags) {
    int (*original)(uint32_t) = dlsym(RTLD_NEXT, "SDL_InitSubSystem");
    int result = original(flags);
    if (!result && (flags & (0x200 | 0x2000))) attach();
    return result;
}
