/* CalcIA - talk to an AI from a Casio Graph 35+E II, tethered over USB.

   The calculator has no network at all. Every question travels through the
   USB cable to host/calcia_server.py on the PC, which asks Claude Code and
   streams the answer back. Unplug the cable and there is no AI: that is the
   point of this proof of concept (no use in an exam room).

   Two calculators can watch each other: each PC writes its own conversation
   to a journal file and reads the other PC's journal (read only). The PC
   sends that other conversation here, and F4 shows it.

   USB uses gint's fxlink bulk interface (vendor class 0xff/0x77):
     calc -> PC   calcia/hello  calcia/ask  calcia/reset  calcia/cancel
                  calcia/banner (inject the banner texts again)
                  calcia/draft  (the line being typed, on MENU)
                  fxlink/video  (copy of the screen after every dupdate())
     PC -> calc   calcia/hello  calcia/chunk  calcia/done  calcia/error
                  calcia/draft  (that line back, when CalcIA starts again)
                  calcia/hclear calcia/hchunk (our chat so far, from the
                                journal, and text injected into it)
                  calcia/pclear (other calculator: name, start over)
                  calcia/pchunk (its conversation so far)
                  calcia/pnew   (a new message of it)
                  calcia/pinfo  (its state: wait, pc, ok, off or none)

   Keys
     ALPHA        input mode: abc -> ABC -> 123
     F2           zoom: 100% (21 columns) -> 80% (25) -> 60% (32)
     SHIFT        next key only: other case (abc/ABC) or a letter (123)
     EXE          send          DEL      delete       AC/ON  clear line
     LEFT/RIGHT   move cursor   UP/DOWN  scroll       EXIT   cancel/clear
     F1 help      F3 video on/off      F4 other calculator (read only)
     F5 new chat  F6 banner texts again       MENU main menu */

#include <gint/display.h>
#include <gint/keyboard.h>
#include <gint/usb.h>
#include <gint/usb-ff-bulk.h>
#include <gint/timer.h>
#include <gint/clock.h>
#include <gint/gint.h>
#include <string.h>
#include <stdlib.h>
#include <stdbool.h>
#include <stdint.h>

#define APP          "calcia"
#define HELLO_TEXT   "CalcIA 1.6 Graph35+E II"

/* gint internal (src/usb/usb_private.h, exported by libgint): clears the
   state of every USB transfer. Used to drop a message stuck waiting for a PC
   before usb_close(), which would otherwise wait for it forever. */
extern void usb_pipe_init_transfers(void);

/* The SH4 is big-endian, USB/fxlink is little-endian */
static uint32_t to_le32(uint32_t x)
{
	return ((x & 0xff) << 24) | ((x & 0xff00) << 8) |
	       ((x >> 8) & 0xff00) | (x >> 24);
}

//---
// Screen geometry (font5x7: 5 px glyphs + 1 px spacing, 8 px per line)
//---

#define CHAT_Y0  9

/* Zoom levels (F2). The status bar always uses gint's 5x7 font; the chat
   and the input line use the font of the zoom level. tools/make_fonts.py
   draws the two small fonts. */
extern font_t font4x6, font3x5;
struct zoom {
	font_t const *font;   /* NULL: gint's 5x7 font */
	char const *name;
	int char_w;           /* Glyph + 1 px of spacing */
	int line_h;           /* Distance between two lines */
	int glyph_h;
};
static struct zoom const zooms[] = {
	{ NULL,     "100%", 6, 8, 7 },     /* 21 columns */
	{ &font4x6, "80%",  5, 7, 6 },     /* 25 columns */
	{ &font3x5, "60%",  4, 6, 5 },     /* 32 columns */
};
#define ZOOMS ((int)(sizeof zooms / sizeof zooms[0]))
static int zoom = 0;
#define Z      (zooms[zoom])
#define COLS   (DWIDTH / Z.char_w)
#define CHAR_W (Z.char_w)
#define LINE_H (Z.line_h)

//---
// State
//---

/* The static RAM region of fx-9860G add-ins only holds a few kB: the large
   buffers below live on the heap, allocated once in main(). */

/* A conversation, kept as a rolling text buffer. There are two: our own chat
   with the AI, and a read-only copy of the other calculator's chat that the
   PC fills in. F4 switches between them. */
struct convo {
	char *buf;
	int len, size;
	int scroll;     /* First visible line */
	bool follow;    /* Keep the view at the bottom */
};
#define LOG_SIZE  6144
#define PEER_SIZE 3072
static struct convo own = { .follow = true };
static struct convo peer = { .follow = true };
static struct convo *cur = &own;      /* The one on screen */

/* The other calculator, as the PC describes it */
#define PEER_NAME_MAX 10
static char peer_name[PEER_NAME_MAX + 1] = "AUTRE";
/* What the status bar says about it, from its PC's heartbeat:
   wait  never seen yet        "attente"
   pc    server on, no calc    "PC seul"
   ok    server and calc on    "en ligne"
   off   seen, now gone        "hors ligne"
   none  no other calculator   "aucune" */
static char const *peer_status = "attente";
static bool peer_unread = false;      /* It wrote since we last looked */

/* Word-wrapped view of the conversation on screen */
#define MAX_LINES 2048
static uint16_t *line_start;
static uint8_t *line_len;
static int line_count = 0;
static bool wrap_dirty = true;

/* Incoming USB message contents */
#define RX_SIZE 1024
static char *rx_buf;

/* Input line */
#define INPUT_MAX 240
static char input[INPUT_MAX + 1];
static int input_len = 0, cursor = 0;

enum { MODE_LOWER, MODE_UPPER, MODE_NUM };
static int mode = MODE_LOWER;
static bool shift = false;

/* Link */
static usb_interface_t const *interfaces[] = { &usb_ff_bulk, NULL };
static bool pc_ready = false;   /* The PC server said hello */
static bool busy = false;       /* Waiting for an answer */
static bool video = true;
static int volatile tick = 0;   /* Set by a 20 Hz timer */
static bool usb_was_open = false;
static int ticks = 0, busy_since = 0;

//---
// Conversations
//---

static void convo_append(struct convo *c, char const *s, int n)
{
	if(!c->buf) return;
	if(n < 0) n = strlen(s);
	if(n > c->size / 2) {
		s += n - c->size / 2;
		n = c->size / 2;
	}
	if(c->len + n > c->size) {
		/* Drop the oldest text, cutting at a line boundary if possible */
		int drop = c->len + n - c->size + c->size / 4;
		if(drop > c->len) drop = c->len;
		char *nl = memchr(c->buf + drop, '\n', c->len - drop);
		if(nl) drop = nl - c->buf + 1;
		memmove(c->buf, c->buf + drop, c->len - drop);
		c->len -= drop;
	}
	for(int i = 0; i < n; i++) {
		char ch = s[i];
		if(ch == '\r') continue;
		if(ch == '\t') ch = ' ';
		if(ch != '\n' && (ch < 32 || ch > 126)) ch = '?';
		c->buf[c->len++] = ch;
	}
	if(c == cur) wrap_dirty = true;
}

/* Our own conversation */
static void log_append(char const *s, int n)
{
	convo_append(&own, s, n);
}

static void convo_clear(struct convo *c)
{
	c->len = 0;
	c->scroll = 0;
	c->follow = true;
	if(c == cur) wrap_dirty = true;
}

static void rewrap(void)
{
	char const *buf = cur->buf;
	int len = buf ? cur->len : 0;

	line_count = 0;
	int i = 0;
	while(i < len && line_count < MAX_LINES) {
		int start = i, n = 0, last_space = -1;
		while(i < len && buf[i] != '\n' && n < COLS) {
			if(buf[i] == ' ') last_space = n;
			i++, n++;
		}
		if(i < len && buf[i] == '\n') {
			i++;
		}
		else if(n == COLS && i < len && buf[i] == ' ') {
			i++;
		}
		else if(n == COLS && i < len && last_space > 0) {
			/* Break the line at the last space, not inside a word */
			i = start + last_space + 1;
			n = last_space;
		}
		line_start[line_count] = start;
		line_len[line_count] = n;
		line_count++;
	}
	wrap_dirty = false;
}

/* F2: 100% -> 80% -> 60% -> 100% */
static void next_zoom(void)
{
	zoom = (zoom + 1) % ZOOMS;
	wrap_dirty = true;
}

/* F4: our chat <-> the other calculator's chat */
static void toggle_view(void)
{
	cur = (cur == &own) ? &peer : &own;
	if(cur == &peer) peer_unread = false;
	wrap_dirty = true;
}

//---
// USB messages
//---

/* Outgoing messages go one at a time and fully asynchronously.

   gint's usb_write_sync_timeout() / usb_commit_sync_timeout() must not be
   used here: on timeout they return but leave the transfer running, with a
   completion callback that writes to a variable on the stack of the function
   that already returned. When a PC finally reads the data, that write
   corrupts the stack and crashes the calculator. usb_close() also waits for
   such a transfer forever.

   Instead, each message is copied to a static buffer and sent with
   usb_write_async() + usb_commit_async(), whose completion flag is static. A
   message that the PC does not read simply stays pending (the status bar
   shows "PC?") until a server reads the USB again; nothing is abandoned. */

enum { TX_IDLE, TX_WRITING, TX_COMMITTING };
static int tx_stage = TX_IDLE;
static int volatile tx_flag = 0;
static int tx_since = 0;              /* Tick when the pending message started */
static uint8_t tx_buf[44 + 12 + 1024] __attribute__((aligned(4)));

/* Advance the pending message, if any */
static void tx_pump(void)
{
	if(tx_stage == TX_WRITING && tx_flag) {
		tx_flag = 0;
		int rc = usb_commit_async(usb_ff_bulk_output(),
			GINT_CALL_SET(&tx_flag));
		if(rc == 0) tx_stage = TX_COMMITTING;
		else if(rc == USB_BUSY) tx_flag = 1;      /* Try again later */
		else tx_stage = TX_IDLE;
	}
	else if(tx_stage == TX_COMMITTING && tx_flag) {
		tx_flag = 0;
		tx_stage = TX_IDLE;
	}
}

static bool tx_busy(void)
{
	tx_pump();
	return tx_stage != TX_IDLE;
}

/* Send an fxlink message made of up to two buffers. Video frames are dropped
   when the previous message is still in flight; other messages wait for it a
   little (without ever abandoning it). */
static bool send_msg(char const *type, char const *app,
	void const *d1, int s1, void const *d2, int s2, bool important)
{
	if(!usb_is_open() || !pc_ready)
		return false;

	int hsize = sizeof(usb_fxlink_header_t);
	if(hsize + s1 + s2 > (int)sizeof tx_buf)
		return false;

	if(tx_busy()) {
		if(!important) return false;
		timeout_t tm = timeout_make_ms(500);
		while(tx_busy() && !timeout_elapsed(&tm))
			sleep_us(1000);
		if(tx_busy()) return false;
	}

	usb_fxlink_header_t h;
	if(!usb_fxlink_fill_header(&h, app, type, s1 + s2))
		return false;
	memcpy(tx_buf, &h, hsize);
	if(s1 > 0) memcpy(tx_buf + hsize, d1, s1);
	if(s2 > 0) memcpy(tx_buf + hsize + s1, d2, s2);

	tx_flag = 0;
	int rc = usb_write_async(usb_ff_bulk_output(), tx_buf, hsize + s1 + s2,
		false, GINT_CALL_SET(&tx_flag));
	if(rc != 0)
		return false;
	tx_stage = TX_WRITING;
	tx_since = ticks;
	tx_pump();
	return true;
}

/* size 0 means strlen(text) */
static bool send_text(char const *type, char const *text, int size)
{
	if(size == 0) size = strlen(text);
	return send_msg(type, APP, text, size, NULL, 0, true);
}

/* dupdate() hook: stream every frame to the PC (live view) */
static void video_hook(void)
{
	if(!video || !pc_ready || !usb_is_open())
		return;
	usb_fxlink_image_t sub;
	sub.width = to_le32(DWIDTH);
	sub.height = to_le32(DHEIGHT);
	sub.pixel_format = to_le32(USB_FXLINK_IMAGE_MONO);
	send_msg("video", "fxlink", &sub, sizeof sub, gint_vram, 1024, false);
}

static void finish_answer(void)
{
	busy = false;
	log_append("\n\n", 2);
}

static void handle_message(usb_fxlink_header_t const *h)
{
	char *buf = rx_buf;
	int size = h->size, kept = 0, got = 0;
	int pipe = usb_ff_bulk_input();
	timeout_t tm = timeout_make_ms(2000);

	/* Read the whole message; keep what fits in the buffer */
	while(got < size) {
		int rc;
		if(kept < RX_SIZE) {
			int want = size - got;
			if(want > RX_SIZE - kept) want = RX_SIZE - kept;
			rc = usb_read_sync_timeout(pipe, buf + kept, want, false,
				&tm);
			if(rc > 0) kept += rc;
		}
		else {
			char trash[256];
			int want = size - got;
			if(want > (int)sizeof trash) want = sizeof trash;
			rc = usb_read_sync_timeout(pipe, trash, want, false, &tm);
		}
		if(rc <= 0) {
			usb_fxlink_drop_transaction();
			return;
		}
		got += rc;
	}

	if(strncmp(h->application, APP, 16) != 0)
		return;

	if(!strncmp(h->type, "hello", 16)) {
		/* A PC (re)connects. gint does not notice when the cable is pulled
		   out: a message that was on its way then stays pending forever,
		   and our hello could never leave after the cable is back. Such a
		   message was for the old connection: drop it (as on MENU). */
		if(tx_busy()) {
			usb_pipe_init_transfers();
			tx_stage = TX_IDLE;
			tx_flag = 0;
		}
		pc_ready = true;
		if(busy) {
			busy = false;
			log_append("[PC redemarre]\n\n", -1);
		}
		send_text("hello", HELLO_TEXT, 0);
	}
	else if(!strncmp(h->type, "chunk", 16)) {
		log_append(buf, kept);
		busy_since = ticks;
	}
	else if(!strncmp(h->type, "done", 16)) {
		if(busy) finish_answer();
	}
	else if(!strncmp(h->type, "error", 16)) {
		log_append("[Erreur] ", -1);
		log_append(buf, kept);
		finish_answer();
	}
	else if(!strncmp(h->type, "draft", 16)) {
		/* The line we were typing before leaving CalcIA: only if nothing
		   was typed since */
		if(input_len == 0) {
			int n = kept < INPUT_MAX ? kept : INPUT_MAX;
			for(int i = 0; i < n; i++) {
				char c = buf[i];
				input[i] = (c >= 32 && c <= 126) ? c : ' ';
			}
			input_len = cursor = n;
			input[input_len] = 0;
		}
	}
	else if(!strncmp(h->type, "hclear", 16)) {
		/* The PC sends our chat again, from its journal */
		convo_clear(&own);
	}
	else if(!strncmp(h->type, "hchunk", 16)) {
		log_append(buf, kept);
	}
	else if(!strncmp(h->type, "pclear", 16)) {
		/* The PC sends the other calculator's chat again from the start */
		int n = 0;
		for(int i = 0; i < kept && n < PEER_NAME_MAX; i++) {
			if(buf[i] > 32 && buf[i] < 127)
				peer_name[n++] = buf[i];
		}
		peer_name[n] = 0;
		if(n == 0) strcpy(peer_name, "AUTRE");
		convo_clear(&peer);
	}
	else if(!strncmp(h->type, "pchunk", 16)) {
		convo_append(&peer, buf, kept);
	}
	else if(!strncmp(h->type, "pnew", 16)) {
		convo_append(&peer, buf, kept);
		if(cur != &peer) peer_unread = true;
	}
	else if(!strncmp(h->type, "pinfo", 16)) {
		static char const *states[][2] = {
			{ "wait", "attente" }, { "pc", "PC seul" },
			{ "ok", "en ligne" }, { "off", "hors ligne" },
			{ "none", "aucune" },
		};
		for(int i = 0; i < 5; i++) {
			int n = strlen(states[i][0]);
			if(kept == n && !strncmp(buf, states[i][0], n))
				peer_status = states[i][1];
		}
	}
}

/* Process incoming messages; returns true if anything changed */
static bool poll_usb(void)
{
	bool changed = false;
	bool open = usb_is_open();

	if(open != usb_was_open) {
		usb_was_open = open;
		changed = true;
		if(!open) {
			pc_ready = false;
			if(busy) {
				busy = false;
				log_append("[USB debranche]\n\n", -1);
			}
		}
	}
	if(!open) return changed;

	usb_fxlink_header_t h;
	int n = 0;
	while(n < 16 && usb_fxlink_handle_messages(&h)) {
		handle_message(&h);
		changed = true;
		n++;
	}
	return changed;
}

/* The PC stopped reading (server closed): stop sending until its next hello.
   The pending message stays queued and leaves as soon as a server reads. */
static bool check_stall(void)
{
	if(!pc_ready || !tx_busy() || ticks - tx_since < 20)
		return false;
	pc_ready = false;
	if(busy) {
		busy = false;
		log_append(" [PC deconnecte]\n\n", -1);
	}
	return true;
}

//---
// Rendering
//
// Rows 0-7 status bar, chat lines from y=9 every 8 px, a dotted separator,
// then 1 to 3 input lines at the bottom (6, 5 or 4 chat lines). The other
// calculator's chat has a single hint line instead of the input.
//---

static int input_lines(void)
{
	if(cur == &peer) return 1;
	int total = (input_len + 2 + COLS - 1) / COLS;
	return total > 3 ? 3 : total;
}

/* Top of the input area, which sits at the bottom of the screen */
static int input_top(void)
{
	return DHEIGHT - input_lines() * LINE_H + (LINE_H - Z.glyph_h);
}

/* Chat lines between the status bar and the dotted separator */
static int chat_lines(void)
{
	return (input_top() - 1 - CHAT_Y0 + 1) / LINE_H;
}

static void render(void)
{
	if(wrap_dirty) rewrap();
	dclear(C_WHITE);

	/* Status bar: whose chat, then the input mode and the link */
	drect(0, 0, DWIDTH - 1, 7, C_BLACK);

	static char const *mode_names[] = { "abc", "ABC", "123" };
	char status[24];
	char const *link;
	static char const spin[] = "|/-\\";
	char spin_str[6] = "IA  ";

	if(!usb_is_open()) link = "USB?";
	else if(!pc_ready) link = "PC?";
	else if(cur == &peer) link = peer_status;
	else if(busy) {
		spin_str[3] = spin[(ticks / 3) & 3];
		link = spin_str;
	}
	else link = "OK";

	if(cur == &peer) {
		dtext(1, 1, C_WHITE, peer_name);
		strcpy(status, link);
	}
	else {
		dtext(1, 1, C_WHITE, peer_unread ? "CalcIA *" : "CalcIA");
		strcpy(status, shift ? "S " : "");
		strcat(status, mode_names[mode]);
		strcat(status, " ");
		strcat(status, link);
	}
	dtext_opt(DWIDTH - 2, 1, C_WHITE, C_NONE, DTEXT_RIGHT, DTEXT_TOP,
		status, -1);

	/* Everything below the status bar uses the font of the zoom level */
	font_t const *old_font = dfont(Z.font);

	/* Input area: ">" + input, 1 to 3 lines, cursor always visible */
	int in_lines = input_lines();
	int input_y = input_top();
	int sep_y = input_y - 1;

	if(cur == &peer) {
		dtext(0, input_y, C_BLACK, "F4/EXIT: retour");
	}
	else {
		int in_total = (input_len + 2 + COLS - 1) / COLS;
		int cursor_line = (cursor + 1) / COLS;
		int in_first = cursor_line - (in_lines - 1);
		if(in_first < 0) in_first = 0;
		if(in_first > in_total - in_lines) in_first = in_total - in_lines;

		static char disp[INPUT_MAX + 2];
		disp[0] = '>';
		memcpy(disp + 1, input, input_len);
		int disp_len = input_len + 1;

		for(int l = 0; l < in_lines; l++) {
			int start = (in_first + l) * COLS;
			if(start >= disp_len) break;
			int n = disp_len - start;
			if(n > COLS) n = COLS;
			dtext_opt(0, input_y + l * LINE_H, C_BLACK, C_NONE,
				DTEXT_LEFT, DTEXT_TOP, disp + start, n);
		}
		/* Blinking block cursor */
		if(((ticks / 8) & 1) == 0 || !pc_ready) {
			int cl = (cursor + 1) / COLS - in_first;
			int cx = ((cursor + 1) % COLS) * CHAR_W;
			int cy = input_y + cl * LINE_H;
			if(cl >= 0 && cl < in_lines)
				drect(cx, cy, cx + CHAR_W - 1, cy + Z.glyph_h - 1,
					C_INVERT);
		}
	}
	for(int x = 0; x < DWIDTH; x += 2)
		dpixel(x, sep_y, C_BLACK);

	/* Conversation */
	int nchat = chat_lines();
	int max_scroll = line_count - nchat;
	if(max_scroll < 0) max_scroll = 0;
	if(cur->follow || cur->scroll > max_scroll) cur->scroll = max_scroll;
	if(cur->scroll < 0) cur->scroll = 0;

	for(int l = 0; l < nchat; l++) {
		int i = cur->scroll + l;
		if(i >= line_count) break;
		dtext_opt(0, CHAT_Y0 + l * LINE_H, C_BLACK, C_NONE, DTEXT_LEFT,
			DTEXT_TOP, cur->buf + line_start[i], line_len[i]);
	}
	/* Scroll indicators */
	if(cur->scroll > 0)
		dtext_opt(DWIDTH - 1, CHAT_Y0, C_BLACK, C_WHITE, DTEXT_RIGHT,
			DTEXT_TOP, "^", -1);
	if(cur->scroll < max_scroll)
		dtext_opt(DWIDTH - 1, CHAT_Y0 + (nchat - 1) * LINE_H, C_BLACK,
			C_WHITE, DTEXT_RIGHT, DTEXT_TOP, "v", -1);

	dfont(old_font);
	dupdate();
}

static void scroll_by(int delta)
{
	if(wrap_dirty) rewrap();
	int bottom = line_count - chat_lines();
	if(bottom < 0) bottom = 0;
	/* Leaving follow mode: start from the current bottom */
	if(cur->follow) cur->scroll = bottom;
	cur->follow = false;
	cur->scroll += delta;
	if(cur->scroll < 0) cur->scroll = 0;
	if(cur->scroll >= bottom) cur->follow = true;
}

static void show_help(void)
{
	static char const *lines[] = {
		"CalcIA - aide  (1/3)",
		"ALPHA abc ABC 123",
		"F2 zoom 100/80/60%",
		"SHIFT: 1 car. alterne",
		"EXE envoyer",
		"DEL effacer AC ligne",
		"<- -> curseur",
		"haut/bas defiler",
		"EXIT annuler/effacer",
		NULL,
		"CalcIA - aide  (2/3)",
		"abc: . espace",
		"x10^ ?  (-) '",
		"x^2 ,  ^ .",
		"123: -> =  F<>D sqrt(",
		"F3 video on/off",
		"F4 voir l'autre calc",
		"F5 nouvelle discuss.",
		"MENU menu principal",
		NULL,
		"CalcIA - aide  (3/3)",
		"F6 bannieres (textes",
		"   du dossier banner)",
		NULL,
	};
	/* Pages are separated by NULL; the last one ends with NULL too */
	int base = 0;
	while(base < (int)(sizeof lines / sizeof lines[0])) {
		dclear(C_WHITE);
		drect(0, 0, DWIDTH - 1, 7, C_BLACK);
		dtext(1, 1, C_WHITE, lines[base]);
		for(int i = 1; lines[base + i]; i++)
			dtext(0, 1 + i * 7, C_BLACK, lines[base + i]);
		dupdate();
		/* Keep reading the USB while the help is shown, so that the PC
		   never waits on us */
		key_event_t ev;
		do {
			tick = 0;
			ev = getkey_opt(GETKEY_NONE, &tick);
			if(ev.type == KEYEV_NONE) {
				ticks++;
				poll_usb();
			}
		} while(ev.type != KEYEV_DOWN);
		if(ev.key == KEY_EXIT) break;
		while(lines[base]) base++;
		base++;
	}
}

//---
// Keyboard input
//---

struct keymap {
	uint8_t key;
	char letter;
	char const *num;
	char const *num_shift;
};

/* Letters follow the ALPHA legends printed on the keyboard */
static struct keymap const keymap[] = {
	{ KEY_XOT,    'a',  "x",     "X" },
	{ KEY_LOG,    'b',  "log(",  "10^" },
	{ KEY_LN,     'c',  "ln(",   "e^" },
	{ KEY_SIN,    'd',  "sin(",  "asin(" },
	{ KEY_COS,    'e',  "cos(",  "acos(" },
	{ KEY_TAN,    'f',  "tan(",  "atan(" },
	{ KEY_FRAC,   'g',  "/",     "%" },
	{ KEY_FD,     'h',  "sqrt(", "!" },
	{ KEY_LEFTP,  'i',  "(",     "[" },
	{ KEY_RIGHTP, 'j',  ")",     "]" },
	{ KEY_COMMA,  'k',  ",",     ";" },
	{ KEY_ARROW,  'l',  "=",     "<" },
	{ KEY_7,      'm',  "7",     NULL },
	{ KEY_8,      'n',  "8",     NULL },
	{ KEY_9,      'o',  "9",     NULL },
	{ KEY_4,      'p',  "4",     NULL },
	{ KEY_5,      'q',  "5",     NULL },
	{ KEY_6,      'r',  "6",     NULL },
	{ KEY_MUL,    's',  "*",     NULL },
	{ KEY_DIV,    't',  "/",     NULL },
	{ KEY_1,      'u',  "1",     NULL },
	{ KEY_2,      'v',  "2",     NULL },
	{ KEY_3,      'w',  "3",     NULL },
	{ KEY_ADD,    'x',  "+",     NULL },
	{ KEY_SUB,    'y',  "-",     NULL },
	{ KEY_0,      'z',  "0",     NULL },
	{ KEY_DOT,    ' ',  ".",     ":" },
	{ KEY_EXP,    '?',  "E",     "pi" },
	{ KEY_NEG,    '\'', "-",     "\"" },
	{ KEY_SQUARE, ',',  "^2",    "sqrt(" },
	{ KEY_POWER,  '.',  "^",     ">" },
	{ 0, 0, NULL, NULL },
};

static void insert_text(char const *s)
{
	int n = strlen(s);
	if(input_len + n > INPUT_MAX) return;
	memmove(input + cursor + n, input + cursor, input_len - cursor);
	memcpy(input + cursor, s, n);
	input_len += n;
	cursor += n;
	input[input_len] = 0;
}

static void clear_input(void)
{
	input_len = cursor = 0;
	input[0] = 0;
}

static void send_question(void)
{
	if(input_len == 0 || busy) return;
	if(!pc_ready) {
		log_append(usb_is_open()
			? "[Lance calcia_server.py sur le PC]\n\n"
			: "[Branche le cable USB]\n\n", -1);
		own.follow = true;
		return;
	}
	log_append("> ", 2);
	log_append(input, input_len);
	log_append("\n", 1);
	own.follow = true;
	if(send_text("ask", input, input_len)) {
		busy = true;
		busy_since = ticks;
		clear_input();
	}
	else {
		log_append("[Echec USB, reessaie]\n\n", -1);
	}
}

static void new_chat(void)
{
	if(busy) send_text("cancel", "", 0);
	busy = false;
	convo_clear(&own);
	log_append("Nouvelle discussion.\n\n", -1);
	send_text("reset", "", 0);
}

static void toggle_video(void)
{
	video = !video;
	log_append(video ? "[Video USB: on]\n\n" : "[Video USB: off]\n\n", -1);
	own.follow = true;
}

static void go_menu(void)
{
	/* Opening another application from the main menu ends this add-in:
	   leave the line being typed with the PC, which gives it back when
	   CalcIA starts again (like the input of the RUN menu). */
	if(pc_ready && send_text("draft", input, 0)) {
		timeout_t tm = timeout_make_ms(400);
		while(tx_busy() && !timeout_elapsed(&tm))
			sleep_us(1000);
	}

	/* usb_close() first waits for pending transfers: a message that waits
	   for a PC that is gone would freeze it. Drop that message (usb_close()
	   clears the transfers right after waiting anyway, and usb_open() resets
	   pipes and FIFOs). */
	if(tx_busy()) {
		usb_pipe_init_transfers();
		tx_stage = TX_IDLE;
		tx_flag = 0;
	}
	/* Give the USB module back to the OS while in the main menu */
	usb_close();
	pc_ready = false;
	gint_osmenu();
	usb_open(interfaces, GINT_CALL_NULL);
}

/* Keys of the other calculator's chat: it is read only, typing is off */
static void handle_key_peer(int key)
{
	switch(key) {
	case KEY_SHIFT:
		shift = !shift;
		return;
	case KEY_F4:
	case KEY_EXIT:
		toggle_view();
		break;
	case KEY_F2:
		next_zoom();
		break;
	case KEY_UP:
		scroll_by(shift ? -5 : -1);
		break;
	case KEY_DOWN:
		scroll_by(shift ? 5 : 1);
		break;
	case KEY_F1:
		show_help();
		break;
	case KEY_F3:
		toggle_video();
		break;
	case KEY_MENU:
		go_menu();
		break;
	default:
		break;
	}
	shift = false;
}

static void handle_key(key_event_t ev)
{
	int key = ev.key;
	bool repeat = (ev.type == KEYEV_HOLD);

	/* Only arrows and DEL repeat when held */
	if(repeat && key != KEY_UP && key != KEY_DOWN && key != KEY_LEFT
		&& key != KEY_RIGHT && key != KEY_DEL)
		return;

	if(cur == &peer) {
		handle_key_peer(key);
		return;
	}

	switch(key) {
	case KEY_SHIFT:
		shift = !shift;
		return;
	case KEY_ALPHA:
		mode = (mode + 1) % 3;
		shift = false;
		return;
	case KEY_F2:
		next_zoom();
		break;
	case KEY_EXE:
		send_question();
		break;
	case KEY_F6:
		/* The PC injects the texts of its banner folder again, in this
		   chat, without starting a new one */
		if(pc_ready) send_text("banner", "", 0);
		else log_append("[Lance calcia_server.py sur le PC]\n\n", -1);
		own.follow = true;
		break;
	case KEY_DEL:
		if(cursor > 0) {
			memmove(input + cursor - 1, input + cursor,
				input_len - cursor);
			input_len--, cursor--;
			input[input_len] = 0;
		}
		break;
	case KEY_ACON:
		clear_input();
		break;
	case KEY_EXIT:
		if(busy) {
			send_text("cancel", "", 0);
			busy = false;
			log_append(" [annule]\n\n", -1);
		}
		else clear_input();
		break;
	case KEY_LEFT:
		if(cursor > 0) cursor--;
		break;
	case KEY_RIGHT:
		if(cursor < input_len) cursor++;
		break;
	case KEY_UP:
		scroll_by(shift ? -5 : -1);
		break;
	case KEY_DOWN:
		scroll_by(shift ? 5 : 1);
		break;
	case KEY_F1:
		show_help();
		break;
	case KEY_F3:
		toggle_video();
		break;
	case KEY_F4:
		toggle_view();
		break;
	case KEY_F5:
		new_chat();
		break;
	case KEY_MENU:
		go_menu();
		break;
	default:
		for(int i = 0; keymap[i].key; i++) {
			if(keymap[i].key != key) continue;
			char s[2] = { keymap[i].letter, 0 };
			if(mode == MODE_NUM) {
				if(shift && keymap[i].num_shift)
					insert_text(keymap[i].num_shift);
				else if(shift)
					insert_text(s);
				else
					insert_text(keymap[i].num);
			}
			else {
				bool upper = (mode == MODE_UPPER) != shift;
				if(upper && s[0] >= 'a' && s[0] <= 'z') s[0] -= 32;
				insert_text(s);
			}
			break;
		}
		break;
	}
	shift = false;
}

//---
// Main loop
//---

int main(void)
{
	own.buf = malloc(LOG_SIZE);
	own.size = LOG_SIZE;
	line_start = malloc(MAX_LINES * sizeof *line_start);
	line_len = malloc(MAX_LINES * sizeof *line_len);
	rx_buf = malloc(RX_SIZE);
	if(!own.buf || !line_start || !line_len || !rx_buf) {
		dclear(C_WHITE);
		dtext(1, 1, C_BLACK, "CalcIA: memoire");
		dtext(1, 9, C_BLACK, "insuffisante.");
		dupdate();
		getkey();
		return 1;
	}
	/* The other calculator's chat is optional: without memory for it, F4
	   just shows an empty page */
	peer.buf = malloc(PEER_SIZE);
	peer.size = peer.buf ? PEER_SIZE : 0;

	log_append(
		"CalcIA - IA via USB\n"
		"Branche le cable et lance calcia_server.py sur le PC.\n"
		"F1: aide  F4: l'autre calculatrice\n\n", -1);
	convo_append(&peer,
		"En attente de l'autre calculatrice...\n\n", -1);

	dupdate_set_hook(GINT_CALL(video_hook));
	usb_open(interfaces, GINT_CALL_NULL);

	/* 20 Hz tick: poll USB, animate, blink the cursor */
	int timer = timer_configure(TIMER_ANY, 50000, GINT_CALL_SET(&tick));
	if(timer >= 0) timer_start(timer);

	bool dirty = true;
	while(1) {
		if(dirty) {
			render();
			dirty = false;
		}

		tick = 0;
		key_event_t ev = getkey_opt(GETKEY_REP_ALL, &tick);

		if(ev.type == KEYEV_DOWN || ev.type == KEYEV_HOLD) {
			handle_key(ev);
			dirty = true;
		}
		if(tick || ev.type == KEYEV_NONE) {
			ticks++;
			if(poll_usb()) dirty = true;
			if(busy && ticks % 3 == 0) dirty = true;
			if(ticks % 8 == 0) dirty = true;
			/* No news for 3 minutes: give up waiting */
			if(busy && ticks - busy_since > 20 * 180) {
				busy = false;
				log_append(" [delai depasse]\n\n", -1);
				dirty = true;
			}
			if(check_stall()) dirty = true;
		}
	}

	return 1;
}
