#ifndef UTF8_TEXT_H
#define UTF8_TEXT_H

#include <stddef.h>
#include <stdint.h>

/*
 * Text from a sender (DACP-ID, Active-Remote, a video's address) as UTF-16 for JNI's NewString. NewStringUTF takes
 * only valid modified UTF-8: any other byte is undefined, and aborts the process under CheckJNI. Pure (no JNI).
 *
 * Writes the UTF-16 units of the len bytes at text to out, which needs room for len units, and returns how many it
 * wrote. A byte that belongs to no valid sequence becomes U+FFFD. Surrogates in three bytes each, which is how Java's
 * modified UTF-8 spells characters past U+FFFF, are kept.
 */
static inline size_t utf8_to_utf16(const char *text, size_t len, uint16_t *out) {
    const unsigned char *s = (const unsigned char *)text;
    size_t i = 0, n = 0;
    while (i < len) {
        const unsigned char c = s[i];
        size_t more = c < 0x80 ? 0 : (c >= 0xC2 && c <= 0xDF) ? 1 : (c >= 0xE0 && c <= 0xEF) ? 2
                    : (c >= 0xF0 && c <= 0xF4) ? 3 : len;
        uint32_t cp = more == 0 ? c : more == 1 ? c & 0x1F : more == 2 ? c & 0x0F : c & 0x07;
        int ok = more < len - i;
        for (size_t k = 1; ok && k <= more; k++) {
            ok = (s[i + k] & 0xC0) == 0x80;
            cp = cp << 6 | (s[i + k] & 0x3F);
        }
        /* longer than it needs to be, or past the last character */
        if (ok && ((more == 2 && cp < 0x800) || (more == 3 && (cp < 0x10000 || cp > 0x10FFFF)))) ok = 0;
        if (!ok) {
            out[n++] = 0xFFFD;
            i++;
        } else {
            if (cp >= 0x10000) {
                out[n++] = (uint16_t)(0xD7C0 + (cp >> 10));
                out[n++] = (uint16_t)(0xDC00 + (cp & 0x3FF));
            } else {
                out[n++] = (uint16_t)cp;
            }
            i += more + 1;
        }
    }
    return n;
}

#endif  /* UTF8_TEXT_H */
