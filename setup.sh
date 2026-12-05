#!/bin/bash
# RetroPie on a PiSugar Whisplay HAT (screen + speakers + button), no Whisplay AI.
#
# Target: the official RetroPie 4.8 image for Pi 2/3/Zero 2 W (legacy graphics, not KMS).
#
#   sudo bash setup.sh                 install (landscape screen)
#   sudo ROTATE=270 bash setup.sh      install, landscape flipped the other way
#   sudo ROTATE=0 bash setup.sh        install, portrait (240x280)
#   sudo bash setup.sh --uninstall     undo everything this script changed
#
# After install, turn the screen any time with:
#   sudo whisplay-rotate               rotate 90 degrees from the current position
#   sudo whisplay-rotate 180           set an exact rotation (0, 90, 180 or 270)
#
# What it sets up:
#   - whisplay-lcd: a small service that copies the Pi's screen to the 1.69" LCD over SPI
#   - WM8960 audio through the kernel's built-in wm8960-soundcard overlay (no driver build)
#   - the HAT button: short press quits the running game, hold 3 s to shut down
#   - a web UI (port 7077) to add game files, plus a phone controller (uses webui.py
#     next to this script, or downloads it from GitHub)

set -e

ROTATE="${ROTATE:-90}"
MARK_BEGIN="# --- whisplay-retropie begin ---"
MARK_END="# --- whisplay-retropie end ---"
SRC_DIR=/usr/local/src/whisplay-retropie
BIN=/usr/local/bin/whisplay-lcd
ROTATE_BIN=/usr/local/bin/whisplay-rotate
AUDIO_BIN=/usr/local/bin/whisplay-audio-init
STATE_DIR=/var/lib/whisplay-retropie
ES_CFG=/opt/retropie/configs/all/emulationstation/es_settings.cfg
RA_CFG=/opt/retropie/configs/all/retroarch.cfg
RA_KEYS='aspect_ratio_index|custom_viewport_width|custom_viewport_height|custom_viewport_x|custom_viewport_y|video_scale_integer'
WEBUI_DIR=/usr/local/lib/whisplay-retropie
WEBUI_URL=https://raw.githubusercontent.com/frogcaller/retropie-whisplay/main/webui.py
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say()  { echo -e "\e[1;36m==>\e[0m $*"; }
warn() { echo -e "\e[1;33m!!\e[0m $*"; }
die()  { echo -e "\e[1;31mXX\e[0m $*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run with sudo: sudo bash $0"
grep -q "Raspberry Pi" /proc/device-tree/model 2>/dev/null || die "This isn't a Raspberry Pi."

if [ -f /boot/firmware/config.txt ]; then
  BOOT=/boot/firmware
else
  BOOT=/boot
fi
CONFIG="$BOOT/config.txt"
CMDLINE="$BOOT/cmdline.txt"
[ -f "$CONFIG" ] || die "Can't find config.txt in $BOOT"

# ---------------------------------------------------------------- uninstall
if [ "$1" = "--uninstall" ]; then
  say "Stopping services"
  systemctl disable --now whisplay-lcd.service whisplay-audio.service whisplay-webui.service 2>/dev/null || true
  rm -f /etc/systemd/system/whisplay-lcd.service /etc/systemd/system/whisplay-audio.service \
        /etc/systemd/system/whisplay-webui.service
  systemctl daemon-reload
  rm -f "$BIN" "$ROTATE_BIN" "$AUDIO_BIN" /etc/default/whisplay-lcd /etc/default/whisplay-webui \
        /etc/modules-load.d/whisplay-uinput.conf
  rm -rf "$SRC_DIR" "$WEBUI_DIR"

  say "Restoring config.txt / cmdline.txt / asound.conf"
  [ -f "$STATE_DIR/config.txt" ] && cp "$STATE_DIR/config.txt" "$CONFIG"
  [ -f "$STATE_DIR/cmdline.txt" ] && cp "$STATE_DIR/cmdline.txt" "$CMDLINE"
  if [ -f "$STATE_DIR/asound.conf" ]; then
    cp "$STATE_DIR/asound.conf" /etc/asound.conf
  elif [ -f "$STATE_DIR/no-asound.conf" ]; then
    rm -f /etc/asound.conf
  fi
  if [ -f "$STATE_DIR/retroarch-keys" ] && [ -f "$RA_CFG" ]; then
    sed -i -E "/^($RA_KEYS) *=/d" "$RA_CFG"
    cat "$STATE_DIR/retroarch-keys" >> "$RA_CFG"
  fi
  rm -rf "$STATE_DIR"
  say "Done. Reboot to finish: sudo reboot"
  exit 0
fi

case "$ROTATE" in
  0|180)  FB_W=240; FB_H=280 ;;
  90|270) FB_W=280; FB_H=240 ;;
  *) die "ROTATE must be 0, 90, 180 or 270" ;;
esac

# ---------------------------------------------------------------- checks
BCM_INC=""
for d in /opt/vc/include /usr/include; do
  [ -f "$d/bcm_host.h" ] && BCM_INC="$d" && break
done
if [ -z "$BCM_INC" ]; then
  die "bcm_host.h (DispmanX) not found. This needs the legacy graphics stack, i.e. the
   official RetroPie 4.8 image for Pi 2/3/Zero 2 W. Newer KMS-only OS images can't
   mirror the screen this way."
fi
command -v gcc >/dev/null || die "gcc not found (sudo apt-get install build-essential)"

if ! ls "$BOOT"/overlays/wm8960-soundcard.dtbo >/dev/null 2>&1; then
  warn "wm8960-soundcard overlay not found in $BOOT/overlays."
  warn "The screen will still work; for sound, update the kernel later with:"
  warn "  sudo apt-get update && sudo apt-get install raspberrypi-kernel"
fi

# ---------------------------------------------------------------- backups (first run only)
mkdir -p "$STATE_DIR"
[ -f "$STATE_DIR/config.txt" ]  || cp "$CONFIG" "$STATE_DIR/config.txt"
[ -f "$STATE_DIR/cmdline.txt" ] || cp "$CMDLINE" "$STATE_DIR/cmdline.txt"
if [ ! -f "$STATE_DIR/asound.conf" ] && [ ! -f "$STATE_DIR/no-asound.conf" ]; then
  if [ -f /etc/asound.conf ]; then cp /etc/asound.conf "$STATE_DIR/asound.conf"
  else touch "$STATE_DIR/no-asound.conf"; fi
fi
say "Backups of the original boot files are in $STATE_DIR"

# ---------------------------------------------------------------- LCD mirror program
say "Building whisplay-lcd"
mkdir -p "$SRC_DIR"
cat > "$SRC_DIR/whisplay-lcd.c" <<'EOF'
// whisplay-lcd: copy the Pi's main display (DispmanX) to the Whisplay HAT's
// 240x280 ST7789P3 LCD over SPI, and handle the HAT's button.
//
// Pins (BCM): DC 27, RST 4, backlight 22 (low = on), button 17 (high = pressed),
// RGB LED 25/24/23 (low = on). SPI0 CE0.
//
// Settings come from environment variables (see /etc/default/whisplay-lcd):
//   WHISPLAY_ROTATE  0/90/180/270   WHISPLAY_SPI_HZ   WHISPLAY_FPS   WHISPLAY_BUTTON 0/1

#include <bcm_host.h>
#include <fcntl.h>
#include <linux/spi/spidev.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <dirent.h>

#define PIN_RST   4
#define PIN_BTN   17
#define PIN_BL    22
#define PIN_LED_B 23
#define PIN_LED_G 24
#define PIN_LED_R 25
#define PIN_DC    27

static volatile uint32_t *gpio;
static int spi_fd = -1;
static uint32_t spi_hz, cur_hz;
static size_t spi_chunk = 4096;
static volatile sig_atomic_t running = 1;
static int lcd_w, lcd_h, off_x, off_y;

static void on_signal(int s) { (void)s; running = 0; }

static int env_int(const char *name, int def) {
  const char *v = getenv(name);
  return (v && *v) ? atoi(v) : def;
}

static void gpio_mode(int pin, int out) {
  volatile uint32_t *reg = gpio + pin / 10;
  int shift = (pin % 10) * 3;
  *reg = (*reg & ~(7u << shift)) | ((out ? 1u : 0u) << shift);
}
static void gpio_write(int pin, int v) { gpio[v ? 7 : 10] = 1u << pin; }  // GPSET0 / GPCLR0
static int gpio_read(int pin) { return (gpio[13] >> pin) & 1; }           // GPLEV0

static int spi_send(const uint8_t *buf, size_t len) {
  while (len) {
    size_t n = len < spi_chunk ? len : spi_chunk;
    struct spi_ioc_transfer t;
    memset(&t, 0, sizeof t);
    t.tx_buf = (uintptr_t)buf;
    t.len = (uint32_t)n;
    t.speed_hz = cur_hz;
    t.bits_per_word = 8;
    if (ioctl(spi_fd, SPI_IOC_MESSAGE(1), &t) < 0) {
      perror("whisplay-lcd: SPI write");
      return -1;
    }
    buf += n;
    len -= n;
  }
  return 0;
}

static void lcd_cmd(uint8_t c, const uint8_t *d, size_t n) {
  gpio_write(PIN_DC, 0);
  spi_send(&c, 1);
  if (n) {
    gpio_write(PIN_DC, 1);
    spi_send(d, n);
  }
}

#define LCD(c, ...) do { static const uint8_t d_[] = {__VA_ARGS__}; lcd_cmd((c), d_, sizeof d_); } while (0)

static void msleep(int ms) { usleep(ms * 1000); }

static void lcd_init(uint8_t madctl) {
  cur_hz = 20000000;  // init slowly, then switch to full speed
  gpio_write(PIN_RST, 1); msleep(100);
  gpio_write(PIN_RST, 0); msleep(100);
  gpio_write(PIN_RST, 1); msleep(120);
  lcd_cmd(0x11, NULL, 0); msleep(120);  // sleep out
  lcd_cmd(0x36, &madctl, 1);            // memory access control (rotation)
  LCD(0x3A, 0x05);                      // RGB565
  LCD(0xB2, 0x0C, 0x0C, 0x00, 0x33, 0x33);
  LCD(0xB7, 0x35);
  LCD(0xBB, 0x32);
  LCD(0xC2, 0x01);
  LCD(0xC3, 0x15);
  LCD(0xC4, 0x20);
  LCD(0xC6, 0x0F);
  LCD(0xD0, 0xA4, 0xA1);
  LCD(0xE0, 0xD0, 0x08, 0x0E, 0x09, 0x09, 0x05, 0x31, 0x33, 0x48, 0x17, 0x14, 0x15, 0x31, 0x34);
  LCD(0xE1, 0xD0, 0x08, 0x0E, 0x09, 0x09, 0x15, 0x31, 0x33, 0x48, 0x17, 0x14, 0x15, 0x31, 0x34);
  lcd_cmd(0x21, NULL, 0);               // inversion on
  lcd_cmd(0x29, NULL, 0);               // display on
  msleep(20);
  cur_hz = spi_hz;
}

static void lcd_window(int x0, int y0, int x1, int y1) {
  x0 += off_x; x1 += off_x; y0 += off_y; y1 += off_y;
  uint8_t c[4] = {(uint8_t)(x0 >> 8), (uint8_t)x0, (uint8_t)(x1 >> 8), (uint8_t)x1};
  uint8_t r[4] = {(uint8_t)(y0 >> 8), (uint8_t)y0, (uint8_t)(y1 >> 8), (uint8_t)y1};
  lcd_cmd(0x2A, c, 4);
  lcd_cmd(0x2B, r, 4);
}

static long ms_since(const struct timespec *t0) {
  struct timespec now;
  clock_gettime(CLOCK_MONOTONIC, &now);
  return (now.tv_sec - t0->tv_sec) * 1000L + (now.tv_nsec - t0->tv_nsec) / 1000000L;
}

// ---- quitting the running game
// RetroPie starts a game as: sh -c runcommand.sh -> bash runcommand.sh -> emulator.
// Stop only what runs *under* runcommand (the emulator), never runcommand itself;
// killing runcommand first leaves the emulator running in the background.

#define MAX_PROCS 4096

static int read_ppid(int pid) {
  char path[64], buf[512];
  snprintf(path, sizeof path, "/proc/%d/stat", pid);
  FILE *f = fopen(path, "r");
  if (!f) return -1;
  size_t n = fread(buf, 1, sizeof buf - 1, f);
  fclose(f);
  buf[n] = 0;
  char *p = strrchr(buf, ')');  // the process name can contain spaces
  int ppid = -1;
  if (!p || sscanf(p + 1, " %*c %d", &ppid) != 1) return -1;
  return ppid;
}

static int is_runcommand(int pid) {
  char path[64], buf[1024];
  snprintf(path, sizeof path, "/proc/%d/cmdline", pid);
  FILE *f = fopen(path, "r");
  if (!f) return 0;
  size_t n = fread(buf, 1, sizeof buf - 1, f);
  fclose(f);
  for (size_t i = 0; i < n; i++) if (!buf[i]) buf[i] = ' ';
  buf[n] = 0;
  return strstr(buf, "runcommand.sh") != NULL;
}

static void quit_game(void) {
  static int pids[MAX_PROCS], ppids[MAX_PROCS], launcher[MAX_PROCS], victims[MAX_PROCS], vparent[MAX_PROCS];
  int count = 0, nvict = 0;

  DIR *d = opendir("/proc");
  if (!d) return;
  struct dirent *e;
  while ((e = readdir(d)) && count < MAX_PROCS) {
    int pid = atoi(e->d_name);
    if (pid <= 0) continue;
    pids[count] = pid;
    ppids[count] = read_ppid(pid);
    launcher[count] = is_runcommand(pid);
    count++;
  }
  closedir(d);

  for (int i = 0; i < count; i++) {
    if (launcher[i]) continue;
    // Walk up the parents: anything below a runcommand process is part of the game.
    int ppid = ppids[i];
    for (int depth = 0; ppid > 1 && depth < 32; depth++) {
      int j;
      for (j = 0; j < count && pids[j] != ppid; j++) {}
      if (j == count) break;
      if (launcher[j]) { victims[nvict] = pids[i]; vparent[nvict++] = ppids[i]; break; }
      ppid = ppids[j];
    }
  }
  if (!nvict) return;

  for (int i = 0; i < nvict; i++) kill(victims[i], SIGTERM);
  // Give it 3 s to close cleanly (RetroArch saves SRAM on exit), then force it,
  // in a child process so the screen keeps updating meanwhile.
  if (fork() == 0) {
    sleep(3);
    for (int i = 0; i < nvict; i++)
      if (read_ppid(victims[i]) == vparent[i]) kill(victims[i], SIGKILL);  // same process, still stuck
    _exit(0);
  }
}

static void poll_button(void) {
  static int pressed = 0, fired = 0;
  static struct timespec down;
  int v = gpio_read(PIN_BTN);
  if (v && !pressed) {
    pressed = 1;
    fired = 0;
    clock_gettime(CLOCK_MONOTONIC, &down);
  } else if (v && pressed && !fired && ms_since(&down) >= 3000) {
    fired = 1;
    gpio_write(PIN_LED_R, 0);  // red while shutting down
    if (system("shutdown -h now") != 0) {}
  } else if (!v && pressed) {
    pressed = 0;
    if (!fired && ms_since(&down) >= 40) quit_game();
  }
}

int main(void) {
  int rotate = env_int("WHISPLAY_ROTATE", 90);
  int fps = env_int("WHISPLAY_FPS", 60);
  int use_button = env_int("WHISPLAY_BUTTON", 1);
  spi_hz = (uint32_t)env_int("WHISPLAY_SPI_HZ", 100000000);
  if (fps < 1) fps = 1;
  if (fps > 120) fps = 120;

  uint8_t madctl;
  switch (rotate) {
    case 0:   lcd_w = 240; lcd_h = 280; madctl = 0x00; off_x = 0;  off_y = 20; break;
    case 180: lcd_w = 240; lcd_h = 280; madctl = 0xC0; off_x = 0;  off_y = 20; break;
    case 270: lcd_w = 280; lcd_h = 240; madctl = 0xA0; off_x = 20; off_y = 0;  break;
    default:  lcd_w = 280; lcd_h = 240; madctl = 0x70; off_x = 20; off_y = 0;  break;
  }

  signal(SIGINT, on_signal);
  signal(SIGTERM, on_signal);
  signal(SIGHUP, on_signal);
  signal(SIGCHLD, SIG_IGN);  // the quit-game helper cleans up after itself

  FILE *f = fopen("/sys/module/spidev/parameters/bufsiz", "r");
  if (f) {
    unsigned long b;
    if (fscanf(f, "%lu", &b) == 1 && b >= 64) spi_chunk = b;
    fclose(f);
  }

  int mfd = open("/dev/gpiomem", O_RDWR | O_SYNC);
  if (mfd < 0) { perror("whisplay-lcd: open /dev/gpiomem"); return 1; }
  void *map = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0);
  close(mfd);
  if (map == MAP_FAILED) { perror("whisplay-lcd: mmap gpio"); return 1; }
  gpio = (volatile uint32_t *)map;

  const int outs[] = {PIN_RST, PIN_BL, PIN_DC, PIN_LED_R, PIN_LED_G, PIN_LED_B};
  for (size_t i = 0; i < sizeof outs / sizeof outs[0]; i++) gpio_mode(outs[i], 1);
  gpio_write(PIN_LED_R, 1);  // LED off (active-low)
  gpio_write(PIN_LED_G, 1);
  gpio_write(PIN_LED_B, 1);
  gpio_write(PIN_BL, 1);     // backlight off until the panel is ready
  gpio_mode(PIN_BTN, 0);

  spi_fd = open("/dev/spidev0.0", O_RDWR);
  if (spi_fd < 0) { perror("whisplay-lcd: open /dev/spidev0.0 (dtparam=spi=on?)"); return 1; }
  uint8_t mode = SPI_MODE_0, bits = 8;
  ioctl(spi_fd, SPI_IOC_WR_MODE, &mode);
  ioctl(spi_fd, SPI_IOC_WR_BITS_PER_WORD, &bits);
  ioctl(spi_fd, SPI_IOC_WR_MAX_SPEED_HZ, &spi_hz);

  size_t frame_bytes = (size_t)lcd_w * lcd_h * 2;
  int pitch = (lcd_w * 2 + 31) & ~31;
  uint8_t *cur = calloc((size_t)pitch * lcd_h, 1);
  uint8_t *prev = calloc((size_t)pitch * lcd_h, 1);
  uint8_t *out = calloc(frame_bytes, 1);
  if (!cur || !prev || !out) { fprintf(stderr, "whisplay-lcd: out of memory\n"); return 1; }

  lcd_init(madctl);
  lcd_window(0, 0, lcd_w - 1, lcd_h - 1);
  lcd_cmd(0x2C, out, frame_bytes);  // clear to black
  gpio_write(PIN_BL, 0);            // backlight on

  bcm_host_init();
  DISPMANX_DISPLAY_HANDLE_T disp = DISPMANX_NO_HANDLE;
  uint32_t img;
  DISPMANX_RESOURCE_HANDLE_T res = vc_dispmanx_resource_create(VC_IMAGE_RGB565, lcd_w, lcd_h, &img);
  VC_RECT_T rect;
  vc_dispmanx_rect_set(&rect, 0, 0, lcd_w, lcd_h);

  int full = 1;
  long frame_ns = 1000000000L / fps;
  struct timespec next;
  clock_gettime(CLOCK_MONOTONIC, &next);

  while (running) {
    if (use_button) poll_button();

    if (disp == DISPMANX_NO_HANDLE) {
      disp = vc_dispmanx_display_open(0);
      full = 1;
    }
    if (disp != DISPMANX_NO_HANDLE && vc_dispmanx_snapshot(disp, res, DISPMANX_NO_ROTATE) == 0) {
      vc_dispmanx_resource_read_data(res, &rect, cur, pitch);

      // Only send the band of rows that changed since the last frame.
      int y0 = -1, y1 = -1;
      for (int y = 0; y < lcd_h; y++) {
        if (full || memcmp(cur + (size_t)y * pitch, prev + (size_t)y * pitch, (size_t)lcd_w * 2)) {
          if (y0 < 0) y0 = y;
          y1 = y;
        }
      }
      if (y0 >= 0) {
        uint8_t *o = out;
        for (int y = y0; y <= y1; y++) {
          const uint16_t *s = (const uint16_t *)(cur + (size_t)y * pitch);
          for (int x = 0; x < lcd_w; x++) {  // panel wants big-endian RGB565
            uint16_t p = s[x];
            *o++ = (uint8_t)(p >> 8);
            *o++ = (uint8_t)p;
          }
          memcpy(prev + (size_t)y * pitch, cur + (size_t)y * pitch, (size_t)lcd_w * 2);
        }
        lcd_window(0, y0, lcd_w - 1, y1);
        lcd_cmd(0x2C, out, (size_t)(o - out));
        full = 0;
      }
    } else if (disp != DISPMANX_NO_HANDLE) {
      vc_dispmanx_display_close(disp);  // display changed or went away; reopen next frame
      disp = DISPMANX_NO_HANDLE;
    }

    next.tv_nsec += frame_ns;
    while (next.tv_nsec >= 1000000000L) { next.tv_nsec -= 1000000000L; next.tv_sec++; }
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    if (now.tv_sec > next.tv_sec || (now.tv_sec == next.tv_sec && now.tv_nsec > next.tv_nsec))
      next = now;  // running behind; don't try to catch up
    else
      clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
  }

  // Blank the panel and turn the backlight off on exit.
  memset(out, 0, frame_bytes);
  lcd_window(0, 0, lcd_w - 1, lcd_h - 1);
  lcd_cmd(0x2C, out, frame_bytes);
  gpio_write(PIN_BL, 1);
  lcd_cmd(0x28, NULL, 0);
  lcd_cmd(0x10, NULL, 0);

  vc_dispmanx_resource_delete(res);
  if (disp != DISPMANX_NO_HANDLE) vc_dispmanx_display_close(disp);
  bcm_host_deinit();
  close(spi_fd);
  return 0;
}
EOF

LIBDIR=/opt/vc/lib
[ -d "$LIBDIR" ] || LIBDIR=/usr/lib
gcc -O2 -Wall -o "$BIN" "$SRC_DIR/whisplay-lcd.c" \
  -I"$BCM_INC" -I"$BCM_INC/interface/vcos/pthreads" -I"$BCM_INC/interface/vmcs_host/linux" \
  -L"$LIBDIR" -Wl,-rpath,"$LIBDIR" -lbcm_host -lvchiq_arm -lvcos -lpthread \
  || die "Build failed."

if [ ! -f /etc/default/whisplay-lcd ]; then
  cat > /etc/default/whisplay-lcd <<EOF
# Screen rotation: 90 or 270 = landscape, 0 or 180 = portrait.
# Change it with: sudo whisplay-rotate   (it also updates the Pi's screen size)
WHISPLAY_ROTATE=$ROTATE
# SPI clock. Drop to 62500000 or 50000000 if you see glitches or noise.
WHISPLAY_SPI_HZ=100000000
WHISPLAY_FPS=60
# Button: short press quits the running game, hold 3 s to shut down. 0 = off.
WHISPLAY_BUTTON=1
EOF
else
  sed -i "s/^WHISPLAY_ROTATE=.*/WHISPLAY_ROTATE=$ROTATE/" /etc/default/whisplay-lcd
fi

cat > "$ROTATE_BIN" <<'EOF'
#!/bin/bash
# Turn the Whisplay screen.
#   sudo whisplay-rotate            rotate 90 degrees from the current position
#   sudo whisplay-rotate 0|90|180|270   set an exact rotation
set -e
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo whisplay-rotate $*"; exit 1; }

DEF=/etc/default/whisplay-lcd
if [ -f /boot/firmware/config.txt ]; then CONFIG=/boot/firmware/config.txt; else CONFIG=/boot/config.txt; fi

cur=$(sed -n 's/^WHISPLAY_ROTATE=//p' "$DEF" 2>/dev/null | tail -1)
cur=${cur:-90}
if [ -n "$1" ]; then new=$1; else new=$(( (cur + 90) % 360 )); fi

case "$new" in
  0|180)  size="240 280" ;;
  90|270) size="280 240" ;;
  *) echo "Rotation must be 0, 90, 180 or 270"; exit 1 ;;
esac

if grep -q '^WHISPLAY_ROTATE=' "$DEF" 2>/dev/null; then
  sed -i "s/^WHISPLAY_ROTATE=.*/WHISPLAY_ROTATE=$new/" "$DEF"
else
  echo "WHISPLAY_ROTATE=$new" >> "$DEF"
fi

old_size=$(sed -n 's/^hdmi_cvt=\([0-9]* [0-9]*\) .*/\1/p' "$CONFIG" | tail -1)
sed -i "s/^hdmi_cvt=[0-9]* [0-9]* /hdmi_cvt=$size /" "$CONFIG"

# Games fill the whole screen: match RetroArch's picture size to the new shape.
RA=/opt/retropie/configs/all/retroarch.cfg
if [ -f "$RA" ]; then
  sed -i -e "s/^custom_viewport_width *=.*/custom_viewport_width = \"${size% *}\"/" \
         -e "s/^custom_viewport_height *=.*/custom_viewport_height = \"${size#* }\"/" "$RA"
fi

echo "Rotation: $cur -> $new"
if [ "$old_size" = "$size" ]; then
  systemctl restart whisplay-lcd
  echo "Done."
else
  echo "Screen changed between portrait and landscape, so the Pi needs a reboot."
  echo "Rebooting in 5 s (Ctrl+C to cancel, then reboot later yourself)..."
  sleep 5
  reboot
fi
EOF
chmod +x "$ROTATE_BIN"

cat > /etc/systemd/system/whisplay-lcd.service <<EOF
[Unit]
Description=Whisplay HAT LCD mirror for RetroPie
DefaultDependencies=no
After=local-fs.target

[Service]
EnvironmentFile=-/etc/default/whisplay-lcd
ExecStart=$BIN
Restart=always
RestartSec=2
Nice=-5

[Install]
WantedBy=multi-user.target
EOF

# ---------------------------------------------------------------- web UI
say "Setting up the web UI (add games + phone controller)"
mkdir -p "$WEBUI_DIR"
if [ -f "$SCRIPT_DIR/webui.py" ]; then
  cp "$SCRIPT_DIR/webui.py" "$WEBUI_DIR/webui.py"
elif wget -q -O "$WEBUI_DIR/webui.py.tmp" "$WEBUI_URL" 2>/dev/null \
  || curl -fsSL -o "$WEBUI_DIR/webui.py.tmp" "$WEBUI_URL" 2>/dev/null; then
  mv "$WEBUI_DIR/webui.py.tmp" "$WEBUI_DIR/webui.py"
else
  rm -f "$WEBUI_DIR/webui.py.tmp"
  warn "Couldn't find webui.py next to setup.sh or download it; skipping the web UI."
fi

# The phone controller is a virtual gamepad made through uinput.
echo uinput > /etc/modules-load.d/whisplay-uinput.conf
modprobe uinput 2>/dev/null || true

# Move installs that still use the old default port (8080) to 7077.
[ -f /etc/default/whisplay-webui ] && sed -i 's/^WEBUI_PORT=8080$/WEBUI_PORT=7077/' /etc/default/whisplay-webui
if [ ! -f /etc/default/whisplay-webui ]; then
  cat > /etc/default/whisplay-webui <<'WEBUI_EOF'
# Web UI port: open http://<pi-ip>:7077 on your phone or computer
WEBUI_PORT=7077
WEBUI_EOF
fi

cat > /etc/systemd/system/whisplay-webui.service <<WEBUI_EOF
[Unit]
Description=Whisplay RetroPie web UI (add games + phone controller)
After=network.target

[Service]
EnvironmentFile=-/etc/default/whisplay-webui
ExecStart=/usr/bin/python3 $WEBUI_DIR/webui.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
WEBUI_EOF

# ---------------------------------------------------------------- audio
say "Setting up WM8960 speaker audio"
cat > "$AUDIO_BIN" <<'EOF'
#!/bin/bash
# Turn on the WM8960's speaker path. Volumes are only set on the first boot,
# so changes you make later in EmulationStation/alsamixer stick.
CARD=wm8960soundcard
for _ in $(seq 1 30); do
  amixer -c "$CARD" info >/dev/null 2>&1 && break
  sleep 1
done
amixer -c "$CARD" info >/dev/null 2>&1 || { echo "whisplay-audio: no $CARD card"; exit 0; }

amixer -q -c "$CARD" cset name='Left Output Mixer PCM Playback Switch' on || true
amixer -q -c "$CARD" cset name='Right Output Mixer PCM Playback Switch' on || true

FLAG=/var/lib/whisplay-retropie/audio-defaults-set
if [ ! -f "$FLAG" ]; then
  amixer -q -c "$CARD" cset name='Playback Volume' 235,235 || true
  amixer -q -c "$CARD" cset name='Speaker Playback Volume' 115,115 || true
  amixer -q -c "$CARD" cset name='Headphone Playback Volume' 100,100 || true
  mkdir -p "$(dirname "$FLAG")" && touch "$FLAG"
  alsactl store "$CARD" 2>/dev/null || true
fi
EOF
chmod +x "$AUDIO_BIN"

cat > /etc/systemd/system/whisplay-audio.service <<EOF
[Unit]
Description=Whisplay HAT speaker setup
After=sound.target alsa-restore.service

[Service]
Type=oneshot
ExecStart=$AUDIO_BIN

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/asound.conf <<'EOF'
# Whisplay HAT (WM8960). dmix lets EmulationStation and emulators share the card.
pcm.!default {
    type plug
    slave.pcm "whisplay"
}
pcm.whisplay {
    type dmix
    ipc_key 4207
    ipc_perm 0666
    slave {
        pcm "hw:wm8960soundcard,0"
        rate 48000
        channels 2
        period_size 1024
        buffer_size 4096
    }
}
ctl.!default {
    type hw
    card wm8960soundcard
}
EOF

# EmulationStation's volume control should drive the "Speaker" mixer.
if [ -f "$ES_CFG" ]; then
  sed -i '/name="AudioCard"/d;/name="AudioDevice"/d' "$ES_CFG"
  echo '<string name="AudioCard" value="default" />' >> "$ES_CFG"
  echo '<string name="AudioDevice" value="Speaker" />' >> "$ES_CFG"
fi

# Games fill the whole screen instead of keeping black bars. (Slightly stretched;
# to keep the original shape, set Aspect Ratio back in the RetroArch menu.)
if [ -f "$RA_CFG" ]; then
  say "Making games fill the screen"
  [ -f "$STATE_DIR/retroarch-keys" ] || grep -E "^($RA_KEYS) *=" "$RA_CFG" > "$STATE_DIR/retroarch-keys" || true
  sed -i -E "/^($RA_KEYS) *=/d" "$RA_CFG"
  cat >> "$RA_CFG" <<RA_EOF
aspect_ratio_index = "23"
custom_viewport_width = "$FB_W"
custom_viewport_height = "$FB_H"
custom_viewport_x = "0"
custom_viewport_y = "0"
video_scale_integer = "false"
RA_EOF
fi

# ---------------------------------------------------------------- config.txt
say "Updating $CONFIG"
# Remove an earlier block from this script, then any lines we're about to set.
sed -i "/^$MARK_BEGIN\$/,/^$MARK_END\$/d" "$CONFIG"
sed -i -E \
  -e '/^[[:space:]]*(hdmi_force_hotplug|hdmi_group|hdmi_mode|hdmi_cvt|disable_overscan|force_eeprom_read)=/d' \
  -e '/^[[:space:]]*dtparam=(spi|audio|i2s|i2c_arm)=/d' \
  -e '/^[[:space:]]*dtoverlay=(wm8960-soundcard|whisplay-soundcard|i2s-mmap)/d' \
  -e 's/^[[:space:]]*(dtoverlay=vc4-f?kms-v3d.*)/#\1  # disabled by whisplay setup (needs legacy graphics)/' \
  "$CONFIG"

cat >> "$CONFIG" <<EOF
$MARK_BEGIN
[all]
# LCD: the Pi renders to a ${FB_W}x${FB_H} screen that whisplay-lcd copies over SPI
hdmi_force_hotplug=1
hdmi_group=2
hdmi_mode=87
hdmi_cvt=$FB_W $FB_H 60 1 0 0 0
disable_overscan=1
dtparam=spi=on
# Audio: WM8960 on I2S/I2C, onboard audio off so the HAT is the only sound card
dtparam=i2c_arm=on
dtparam=i2s=on
dtparam=audio=off
dtoverlay=wm8960-soundcard
# Ignore the HAT's EEPROM so it doesn't auto-load the Whisplay AI driver overlay
force_eeprom_read=0
$MARK_END
EOF

# Bigger SPI transfers = fewer calls per frame.
if ! grep -q "spidev.bufsiz=" "$CMDLINE"; then
  sed -i '1 s/$/ spidev.bufsiz=65536/' "$CMDLINE"
fi

# ---------------------------------------------------------------- enable
systemctl daemon-reload
systemctl enable whisplay-lcd.service whisplay-audio.service >/dev/null
if [ -f "$WEBUI_DIR/webui.py" ]; then
  systemctl enable whisplay-webui.service >/dev/null
  systemctl restart whisplay-webui.service || true
fi

say "Done. Reboot to start: sudo reboot"
echo
echo "  Rotate screen:     sudo whisplay-rotate  (90 degrees each time, or: sudo whisplay-rotate 180)"
echo "  Screen settings:   /etc/default/whisplay-lcd  (then: sudo systemctl restart whisplay-lcd)"
echo "  Test sound:        speaker-test -c2 -t wav -l1"
echo "  Volume:            alsamixer  (or EmulationStation > Sound Settings)"
echo "  Button:            short press = quit game, hold 3 s = shut down"
PORT=$(sed -n 's/^WEBUI_PORT=//p' /etc/default/whisplay-webui 2>/dev/null)
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo "  Web UI:            http://${IP:-<pi-ip>}:${PORT:-7077}  (add games, phone controller)"
echo "  Undo everything:   sudo bash $0 --uninstall"
