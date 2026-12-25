/**
 *  Copyright (C) 2011-2012  Juho Vähä-Herttua
 *
 *  This library is free software; you can redistribute it and/or
 *  modify it under the terms of the GNU Lesser General Public
 *  License as published by the Free Software Foundation; either
 *  version 2.1 of the License, or (at your option) any later version.
 *
 *  This library is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
 *  Lesser General Public License for more details.
 *
 *==================================================================
 * modified by fduncanh 2021
 * Modified in 2026 by GlassOS Aerial; see patches/UxPlay/ and THIRD_PARTY_NOTICES.md
 * for what changed and when.
 */

#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <stdio.h>

#include "http_request.h"
#include "llhttp/llhttp.h"

/* GlassOS: what one request may hold. A sender's own are far below: cover art is the largest body. raop.c refuses
 * more than 20 headers, or a value over 1024 bytes, with an answer; these only bound the memory until then. */
#define MAX_URL_LEN 8192
#define MAX_HEADERS 100
#define MAX_HEADERS_LEN 65536       /* names and values together */
#define MAX_BODY_LEN (8 * 1024 * 1024)

struct http_request_s {
    llhttp_t parser;
    llhttp_settings_t parser_settings;

    bool is_reverse;  // if true, this is a reverse-response from client
    const char *method;
    char *url;
    char protocol[16];

    char **headers;
    int headers_size;
    int headers_index;
    size_t headers_len;

    char *data;
    int datalen;
    int datasize;

    int complete;
};

/* GlassOS: appends to a string that may arrive in pieces (*str may be NULL). Returns -1, with *str as it was, if it
 * would get longer than max or memory runs out. */
static int
append_text(char **str, const char *at, size_t length, size_t max)
{
    size_t len = *str ? strlen(*str) : 0;
    if (length > max || len > max - length) {
        return -1;
    }
    char *longer = realloc(*str, len + length + 1);
    if (!longer) {
        return -1;
    }
    memcpy(longer + len, at, length);
    longer[len + length] = '\0';
    *str = longer;
    return 0;
}

/* GlassOS: a callback that returns -1 makes the parser report an error, and httpd then drops the connection */
static int
on_url(llhttp_t *parser, const char *at, size_t length)
{
    http_request_t *request = parser->data;
    return append_text(&request->url, at, length, MAX_URL_LEN);
}

/* GlassOS: "RTSP" or "HTTP", then the "1.0" after the slash. This was read from the bytes after the URL, which may not
 * have arrived yet. */
static int
on_protocol(llhttp_t *parser, const char *at, size_t length)
{
    http_request_t *request = parser->data;
    size_t len = strlen(request->protocol);
    if (length >= sizeof(request->protocol) - len) {
        return -1;
    }
    memcpy(request->protocol + len, at, length);
    request->protocol[len + length] = '\0';
    return 0;
}

static int
on_protocol_complete(llhttp_t *parser)
{
    return on_protocol(parser, "/", 1);
}

static int
on_header_field(llhttp_t *parser, const char *at, size_t length)
{
    http_request_t *request = parser->data;

    /* Check if our index is a value */
    if (request->headers_index%2 == 1) {
        request->headers_index++;
    }

    /* Allocate space for new field-value pair */
    if (request->headers_index == request->headers_size) {
        if (request->headers_size >= 2*MAX_HEADERS) {
            return -1;
        }
        char **headers = realloc(request->headers,
                                 (request->headers_size + 2)*sizeof(char*));
        if (!headers) {
            return -1;
        }
        request->headers = headers;
        /* GlassOS: both strings exist from the start, so that an empty value is "" and not NULL */
        request->headers[request->headers_index] = calloc(1, 1);
        request->headers[request->headers_index+1] = calloc(1, 1);
        request->headers_size += 2;
        if (!request->headers[request->headers_index] || !request->headers[request->headers_index+1]) {
            return -1;
        }
    }

    request->headers_len += length;
    return append_text(&request->headers[request->headers_index], at, length,
                       request->headers_len > MAX_HEADERS_LEN ? 0 : MAX_HEADERS_LEN);
}

/* GlassOS: the name is complete: what follows is its value, also when that is empty and on_header_value never called */
static int
on_header_field_complete(llhttp_t *parser)
{
    http_request_t *request = parser->data;

    /* Check if our index is a field */
    if (request->headers_index%2 == 0 && request->headers_index < request->headers_size) {
        request->headers_index++;
    }
    return 0;
}

static int
on_header_value(llhttp_t *parser, const char *at, size_t length)
{
    http_request_t *request = parser->data;

    if (request->headers_index >= request->headers_size) {
        return -1;
    }
    request->headers_len += length;
    return append_text(&request->headers[request->headers_index], at, length,
                       request->headers_len > MAX_HEADERS_LEN ? 0 : MAX_HEADERS_LEN);
}

/* GlassOS: refuses a body that is too long before any of it is read */
static int
on_headers_complete(llhttp_t *parser)
{
    return parser->content_length > MAX_BODY_LEN ? -1 : 0;
}

static int
on_body(llhttp_t *parser, const char *at, size_t length)
{
    http_request_t *request = parser->data;

    /* GlassOS: a chunked body does not say its length first */
    if (length > (size_t) (MAX_BODY_LEN - request->datalen)) {
        return -1;
    }
    if (request->datalen + (int) length > request->datasize) {
        int datasize = request->datasize ? request->datasize : 1024;
        while (datasize < request->datalen + (int) length) {
            datasize *= 2;
        }
        char *data = realloc(request->data, datasize);
        if (!data) {
            return -1;
        }
        request->data = data;
        request->datasize = datasize;
    }

    memcpy(request->data+request->datalen, at, length);
    request->datalen += length;
    return 0;
}

static int
on_message_complete(llhttp_t *parser)
{
    http_request_t *request = parser->data;

    request->method = llhttp_method_name(request->parser.method);
    request->complete = 1;
    /* GlassOS: stop here: what follows is another request, and was added to this one */
    return HPE_PAUSED;
}

http_request_t *
http_request_init(void)
{
    http_request_t *request = calloc(1, sizeof(http_request_t));
    if (!request) {
        return NULL;
    }

    llhttp_settings_init(&request->parser_settings);
    request->parser_settings.on_url = &on_url;
    request->parser_settings.on_protocol = &on_protocol;
    request->parser_settings.on_protocol_complete = &on_protocol_complete;
    request->parser_settings.on_version = &on_protocol;
    request->parser_settings.on_header_field = &on_header_field;
    request->parser_settings.on_header_field_complete = &on_header_field_complete;
    request->parser_settings.on_header_value = &on_header_value;
    request->parser_settings.on_headers_complete = &on_headers_complete;
    request->parser_settings.on_body = &on_body;
    request->parser_settings.on_message_complete = &on_message_complete;

    llhttp_init(&request->parser, HTTP_REQUEST, &request->parser_settings);
    request->parser.data = request;
    request->is_reverse = false;
    return request;
}

void
http_request_destroy(http_request_t *request)
{
    if (request) {
        free(request->url);
        for (int i = 0; i < request->headers_size; i++) {
            free(request->headers[i]);
        }
        free(request->headers);
        free(request->data);
        free(request);
    }
}

/* GlassOS: returns how much of the data belongs to this request: less than datalen if it is complete before the end */
int
http_request_add_data(http_request_t *request, const char *data, int datalen)
{
    assert(request);

    int used = datalen;
    if (llhttp_execute(&request->parser, data, datalen) == HPE_PAUSED) {
        const char *end = llhttp_get_error_pos(&request->parser);
        if (end && end >= data && end <= data + datalen) {
            used = (int) (end - data);
        }
        llhttp_resume(&request->parser);
    }

    /* support for "Upgrade" to reverse http ("PTTH/1.0") protocol */
    llhttp_resume_after_upgrade(&request->parser);

    return used;
}

int
http_request_is_complete(http_request_t *request)
{
    assert(request);
    return request->complete;
}

int
http_request_has_error(http_request_t *request)
{
    assert(request);
    if (request->is_reverse) {
        return 0;
    }
    return (llhttp_get_errno(&request->parser) != HPE_OK);
}

const char *
http_request_get_error_name(http_request_t *request)
{
    assert(request);
    if (request->is_reverse) {
        return NULL;
    }
    return llhttp_errno_name(llhttp_get_errno(&request->parser));
}

const char *
http_request_get_error_description(http_request_t *request)
{
    assert(request);
    if (request->is_reverse) {
        return NULL;
    }
    return llhttp_get_error_reason(&request->parser);
}

const char *
http_request_get_method(http_request_t *request)
{
    assert(request);
    if (request->is_reverse) {
        return NULL;
    }
    return request->method;
}

const char *
http_request_get_url(http_request_t *request)
{
    assert(request);
    if (request->is_reverse) {
        return NULL;
    }
    return request->url;
}

const char *
http_request_get_protocol(http_request_t *request)
{
    assert(request);
    if (request->is_reverse) {
        return NULL;
    }
    return request->protocol;
}

const char *
http_request_get_header(http_request_t *request, const char *name)
{
    assert(request);
    if (request->is_reverse) {
        return NULL;
    }

    for (int i = 0; i < request->headers_size; i += 2) {
        if (!strcmp(request->headers[i], name)) {
            return request->headers[i+1];
        }
    }
    return NULL;
}

size_t
http_request_header_get_size(http_request_t *request, int *num_fields, size_t *max_field_len, size_t *max_value_len) {
    size_t total = 0;
    if (max_field_len) {
        *max_field_len = 0;
    }
    if (max_value_len) {
        *max_value_len = 0;
    }
    if (num_fields) {
        *num_fields = request->headers_size / 2;
    }
    /* GlassOS: names and values; this skipped the values */
    for (int i = 0; i < request->headers_size; i++) {
        size_t len = strlen(request->headers[i]);
        size_t *max_len = (i % 2 == 0 ? max_field_len : max_value_len);
        total += len;
        if (max_len && len > *max_len) {
            *max_len = len;
        }
    }
    return total;
}

const char *
http_request_get_data(http_request_t *request, int *datalen)
{
    assert(request);
    if (datalen) {
        *datalen = request->datalen;
    }
    return request->data;
}

int 
http_request_get_header_string(http_request_t *request, char **header_str)
{
    if(!request || request->headers_size == 0) {
        *header_str = NULL;
        return 0;
    }
    if (request->is_reverse) {
        *header_str = NULL;
        return 0;
    }    
    int len = 0;
    for (int i = 0; i < request->headers_size; i++) {
        len += strlen(request->headers[i]);
        if (i % 2 == 0) {
            len += 2;
        } else {
            len++;
        }
    }
    char *str = (char *) calloc(len+1, sizeof(char));
    *header_str = str;
    if (!str) {
        return 0;
    }
    char *p = str;
    int n = len + 1;
    for (int i = 0; i < request->headers_size; i++) {
        int hlen = strlen(request->headers[i]); 
        snprintf(p, n, "%s", request->headers[i]);
        n -= hlen;
        p += hlen;
        if (i % 2 == 0) {
            snprintf(p, n, ": ");
            n -= 2;
            p += 2;
        } else {
            snprintf(p, n, "\n");
            n--;
            p++;
        }
    }
    return len;
}

bool http_request_is_reverse(http_request_t *request) {
    return request->is_reverse;
}

void http_request_set_reverse(http_request_t *request) {
    request->is_reverse = true;
}
