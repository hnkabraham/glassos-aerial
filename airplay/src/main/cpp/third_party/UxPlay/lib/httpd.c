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
 *===================================================================
 * modified by fduncanh 2022-2026
 * Modified in 2026 by GlassOS Aerial; see patches/UxPlay/ and THIRD_PARTY_NOTICES.md
 * for what changed and when.
 */

#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <fcntl.h>
#include <time.h>

#include "httpd.h"
#include "netutils.h"
#include "http_request.h"
#include "compat.h"
#include "logger.h"
#include "utils.h"

static const char *typename[] = {
    [CONNECTION_TYPE_UNKNOWN] = "Unknown",
    [CONNECTION_TYPE_RAOP]    = "RAOP",
    [CONNECTION_TYPE_AIRPLAY] = "AirPlay",
    [CONNECTION_TYPE_PTTH]    = "AirPlay (reversed)",
    [CONNECTION_TYPE_HLS]     = "HLS"
};

struct http_connection_s {
    int connected;
    int socket_fd;
    void *user_data;
    connection_type_t type;
    http_request_t *request;
    int pending_remove;

    /* GlassOS: the first bytes of a message, until there are enough to tell a request from a reverse-http response */
    char start[8];
    int start_len;
    /* GlassOS: what the client has not taken yet of its responses; nothing more is read from it until it has */
    char *unsent;
    int unsent_len;
    bool close_when_sent;
    /* GlassOS: whether the client has completed a request, and when we last heard from it (or it from us) after that;
     * before that, when it connected */
    bool served;
    int64_t since;
};
typedef struct http_connection_s http_connection_t;

struct httpd_s {
    logger_t *logger;
    httpd_callbacks_t callbacks;
    int max_connections;
    int open_connections;
    http_connection_t *connections;
    char nohold;

    /* These variables only edited mutex locked */
    /* GlassOS: and connected, type and pending_remove of the connections, since removals are also requested from other
     * threads. Only the httpd thread changes the rest, so it needs no lock to read any but pending_remove. */
    int running;
    int joined;
    thread_handle_t thread;
    mutex_handle_t run_mutex;

    /* GlassOS: a pipe that ends the wait in select() at once, to stop or to remove connections */
    int wake_fds[2];

    /* Server fds for accepting connections */
    int server_fd4;
    int server_fd6;
};

/* GlassOS: how long, in ms, a client may take for its first request, stop in the middle of a later one, or leave a
 * response unread */
#define CLIENT_TIMEOUT 10000

static int64_t
httpd_get_time(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t) now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static bool
httpd_would_block(int sock_err)
{
    return sock_err == SOCKET_ERRORNAME(EAGAIN) || sock_err == SOCKET_ERRORNAME(EWOULDBLOCK) ||
        sock_err == SOCKET_ERRORNAME(EINTR);
}

/* GlassOS: select() has no room for higher numbers, and no call on a socket may keep the httpd thread waiting */
static int
httpd_prepare_socket(int fd)
{
    if (fd < 0 || fd >= FD_SETSIZE) {
        return -1;
    }
    int flags = fcntl(fd, F_GETFL, 0);
    return (flags == -1) ? -1 : fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

/* GlassOS: called with run_mutex locked */
static void
httpd_wake(httpd_t *httpd)
{
    if (httpd->wake_fds[1] != -1) {
        /* if this fails the pipe is full, which wakes the thread as well */
        ssize_t ret = write(httpd->wake_fds[1], "", 1);
        (void) ret;
    }
}

static void
httpd_close_wake_fds(httpd_t *httpd)
{
    for (int i = 0; i < 2; i++) {
        if (httpd->wake_fds[i] != -1) {
            close(httpd->wake_fds[i]);
            httpd->wake_fds[i] = -1;
        }
    }
}

const char *
httpd_get_connection_typename (connection_type_t type) {
  return typename[type];
}

int
httpd_get_connection_socket (httpd_t *httpd, void *user_data) {
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
	if (!connection->connected) {
            continue;
        }
        if (connection->user_data == user_data) {
            return connection->socket_fd;
        }
    }
    return -1;
}

int
httpd_set_connection_type (httpd_t *httpd, void *user_data, connection_type_t type) {
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
	if (!connection->connected) {
            continue;
        }
        if (connection->user_data == user_data) {
            MUTEX_LOCK(httpd->run_mutex);
            connection->type = type;
            MUTEX_UNLOCK(httpd->run_mutex);
            return i;
        }
    }
    return -1;
}
  
int
httpd_count_connection_type (httpd_t *httpd, connection_type_t type) {
    int count = 0;
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (!connection->connected) {
            continue;
        }
        if (connection->type == type) {
            count++;
        }
    }
    return count;
}

int
httpd_get_connection_socket_by_type (httpd_t *httpd, connection_type_t type, int instance){
    int count = 0;
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (!connection->connected) {
            continue;
        }
        if (connection->type == type) {
            count++;
            if (count == instance) {
                return connection->socket_fd;
            }
        }
    }
    return -1;   /* GlassOS: not 0, which is a socket like any other */
}

void *
httpd_get_connection_by_type (httpd_t *httpd, connection_type_t type, int instance){
    int count = 0;
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (!connection->connected) {
            continue;
        }
        if (connection->type == type) {
            count++;
            if (count == instance) {
                return connection->user_data;
            }
        }
    }
    return NULL;
}

#define MAX_CONNECTIONS 12  /* value used in AppleTV 3*/
httpd_t *
httpd_init(logger_t *logger, httpd_callbacks_t *callbacks, int nohold)
{
    httpd_t *httpd;
    assert(logger);
    assert(callbacks);

    /* Allocate the httpd_t structure */
    httpd = calloc(1, sizeof(httpd_t));
    if (!httpd) {
        return NULL;
    }

    httpd->nohold = (nohold ? 1 : 0);
    httpd->max_connections = MAX_CONNECTIONS;  
    httpd->connections = calloc(httpd->max_connections, sizeof(http_connection_t));
    if (!httpd->connections) {
        free(httpd);
        return NULL;
    }
    for (int i = 0; i < httpd->max_connections; i++) {
        httpd->connections[i].connected = 0;
        httpd->connections[i].socket_fd = -1;
        httpd->connections[i].user_data = NULL;
        httpd->connections[i].type = CONNECTION_TYPE_UNKNOWN;
        httpd->connections[i].request = NULL;
        httpd->connections[i].pending_remove = 0;
    }

    /* Use the logger provided */
    httpd->logger = logger;

    /* Save callback pointers */
    memcpy(&httpd->callbacks, callbacks, sizeof(httpd_callbacks_t));

    /* Initial status joined */
    httpd->running = 0;
    httpd->joined = 1;
    MUTEX_CREATE(httpd->run_mutex);
    httpd->wake_fds[0] = -1;
    httpd->wake_fds[1] = -1;
    httpd->server_fd4 = -1;
    httpd->server_fd6 = -1;

    return httpd;
}

void
httpd_destroy(httpd_t *httpd)
{
    if (httpd) {
        httpd_stop(httpd);
        MUTEX_DESTROY(httpd->run_mutex);
        free(httpd->connections);
        free(httpd);
    }
}

static int
httpd_is_removal_requested(httpd_t *httpd, http_connection_t *connection)
{
    MUTEX_LOCK(httpd->run_mutex);
    int pending_remove = connection->pending_remove;
    MUTEX_UNLOCK(httpd->run_mutex);
    return pending_remove;
}

static void
httpd_remove_connection(httpd_t *httpd, http_connection_t *connection, int sock_err)
{
    int socket_fd = connection->socket_fd;
    if (sock_err) {
        logger_log(httpd->logger, LOGGER_ERR, "httpd: recv error %d on socket %d: %s",
                   sock_err, socket_fd, SOCKET_ERROR_STRING(sock_err));
    }
    if (httpd_is_removal_requested(httpd, connection)) {
        logger_log(httpd->logger, LOGGER_DEBUG, "connection removal was requested");
    }
    if (connection->request) {
        http_request_destroy(connection->request);
        connection->request = NULL;
    }
    logger_log(httpd->logger, LOGGER_DEBUG, "removing connection type %s socket %d conn %p", typename[connection->type],
               socket_fd, connection->user_data);
    if (connection->user_data) {
        httpd->callbacks.conn_destroy(connection->user_data);
        connection->user_data = NULL;
    }
    if (socket_fd != -1) {
        if (connection->unsent) {
            /* GlassOS: the client does not read: the system must not keep the response for it either */
            struct linger reset = { .l_onoff = 1, .l_linger = 0 };
            setsockopt(socket_fd, SOL_SOCKET, SO_LINGER, &reset, sizeof(reset));
        } else if (!sock_err) {
            shutdown(socket_fd, SHUT_WR);
        }
        int ret = CLOSESOCKET(socket_fd);
        connection->socket_fd = -1;
        if (ret == -1) {
            logger_log(httpd->logger, LOGGER_ERR, "httpd error in CLOSESOCKET: %d %s", errno, SOCKET_ERROR_STRING(errno));
        } else {
            logger_log(httpd->logger, LOGGER_INFO, "Connection closed on socket %d", socket_fd);
        }
    }
    free(connection->unsent);
    connection->unsent = NULL;
    connection->unsent_len = 0;
    connection->start_len = 0;
    MUTEX_LOCK(httpd->run_mutex);
    if (connection->connected) {
        connection->connected = 0;
        httpd->open_connections--;
    }
    connection->pending_remove = 0;
    connection->type = CONNECTION_TYPE_UNKNOWN;
    MUTEX_UNLOCK(httpd->run_mutex);
}

/* GlassOS: removes a client that leaves us waiting in the middle of something. Between complete requests it never does,
 * and neither does a reversed connection, where we ask and it answers. now is when select() returned: what a client sent
 * while another one's request was handled is only seen in the next pass. */
static void
httpd_remove_if_stalled(httpd_t *httpd, http_connection_t *connection, int64_t now)
{
    bool waiting = (!connection->served || connection->unsent ||
                    ((connection->request || connection->start_len) && connection->type != CONNECTION_TYPE_PTTH));
    if (waiting && now - connection->since > CLIENT_TIMEOUT) {
        logger_log(httpd->logger, LOGGER_INFO, "The client on socket %d stopped in the middle", connection->socket_fd);
        httpd_remove_connection(httpd, connection, 0);
    }
}

/* GlassOS: which connection makes room for a new one when all are taken, or -1: the oldest of those without a complete
 * request, or else of those that belong to no known client (yet) */
static int
httpd_get_expendable_connection(httpd_t *httpd)
{
    int found = -1;
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (!connection->connected || connection->type != CONNECTION_TYPE_UNKNOWN) {
            continue;
        }
        http_connection_t *other = (found == -1 ? NULL : &httpd->connections[found]);
        if (!other || (connection->served == other->served ? connection->since < other->since : other->served)) {
            found = i;
        }
    }
    return found;
}

static int
httpd_add_connection(httpd_t *httpd, int fd, unsigned char *local, int local_len, unsigned char *remote,
                     int remote_len, unsigned int zone_id)
{
    void *user_data;
    int i;

    for (i=0; i<httpd->max_connections; i++) {
        if (!httpd->connections[i].connected) {
            break;
        }
    }
    if (i == httpd->max_connections) {
        i = httpd_get_expendable_connection(httpd);
        if (i == -1) {
            /* This code should never be reached, we do not select server_fds when full */
            logger_log(httpd->logger, LOGGER_INFO, "Max connections reached");
            return -1;
        }
        logger_log(httpd->logger, LOGGER_INFO, "Max connections reached: closing the one on socket %d",
                   httpd->connections[i].socket_fd);
        httpd_remove_connection(httpd, &httpd->connections[i], 0);
    }
    user_data = httpd->callbacks.conn_init(httpd->callbacks.opaque, local, local_len, remote, remote_len, zone_id);
    if (!user_data) {
        logger_log(httpd->logger, LOGGER_ERR, "Error initializing HTTP request handler");
        return -1;
    }

    httpd->open_connections++;
    httpd->connections[i].socket_fd = fd;
    httpd->connections[i].user_data = user_data;
    httpd->connections[i].start_len = 0;
    httpd->connections[i].close_when_sent = false;
    httpd->connections[i].served = false;
    httpd->connections[i].since = httpd_get_time();
    MUTEX_LOCK(httpd->run_mutex);
    httpd->connections[i].connected = 1;
    httpd->connections[i].pending_remove = 0;
    httpd->connections[i].type = CONNECTION_TYPE_UNKNOWN;   //should not be necessary ...
    MUTEX_UNLOCK(httpd->run_mutex);
    return 0;
}

static int
httpd_accept_connection(httpd_t *httpd, int server_fd, int is_ipv6)
{
    struct sockaddr_storage remote_saddr;
    socklen_t remote_saddrlen;
    struct sockaddr_storage local_saddr;
    socklen_t local_saddrlen;
    unsigned char *local, *remote;
    unsigned short port;
    unsigned int local_zone_id, remote_zone_id;
    int local_len, remote_len;
    int ret, fd;

    remote_saddrlen = sizeof(remote_saddr);
    fd = accept(server_fd, (struct sockaddr *)&remote_saddr, &remote_saddrlen);
    if (fd == -1) {
        int sock_err = SOCKET_GET_ERROR();
        if (httpd_would_block(sock_err) || sock_err == SOCKET_ERRORNAME(ECONNABORTED)) {
            /* GlassOS: the client has gone again */
            return 0;
        }
        logger_log(httpd->logger, LOGGER_ERR, "httpd: error in accept: %d %s",
                   sock_err, SOCKET_ERROR_STRING(sock_err));
        return -1;
    }

    if (httpd_prepare_socket(fd) == -1) {
        logger_log(httpd->logger, LOGGER_ERR, "httpd: cannot use socket %d", fd);
        CLOSESOCKET(fd);
        return -1;
    }
#ifdef SO_NOSIGPIPE
    int nosigpipe = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &nosigpipe, sizeof(nosigpipe));
#endif

    local_saddrlen = sizeof(local_saddr);
    ret = getsockname(fd, (struct sockaddr *)&local_saddr, &local_saddrlen);
    if (ret == -1) {
        shutdown(fd, SHUT_RDWR);
        CLOSESOCKET(fd);
        return 0;
    }

    local = netutils_get_address(&local_saddr, &local_len, &local_zone_id, &port);   
    logger_log(httpd->logger, LOGGER_INFO, "Accepted %s client on socket %d, port %u",
               (is_ipv6 ? "IPv6"  : "IPv4"), fd, port);
    remote = netutils_get_address(&remote_saddr, &remote_len, &remote_zone_id, NULL);

    // is it correct that ipv6 link-local local and remote zone id should be the same?
    // GlassOS: not if only one of the addresses is link-local; the remote one is the one we send to
    if (local_zone_id != remote_zone_id) {
        logger_log(httpd->logger, LOGGER_INFO, "ipv6 zone_id mismatch: local_zone_id = %u, remote_zone_id = %u",
		   local_zone_id, remote_zone_id);
    }      

    ret = httpd_add_connection(httpd, fd, local, local_len, remote, remote_len,
                               remote_zone_id ? remote_zone_id : local_zone_id);
    if (ret == -1) {
        shutdown(fd, SHUT_RDWR);
        CLOSESOCKET(fd);
        return 0;
    }
    return 1;
}

bool
httpd_nohold(httpd_t *httpd) {
    return (httpd->nohold ? true: false);
}

void
httpd_remove_known_connections(httpd_t *httpd) {
    MUTEX_LOCK(httpd->run_mutex);
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (!connection->connected || connection->type == CONNECTION_TYPE_UNKNOWN) {
            continue;
        }
        connection->pending_remove = 1;
    }
    httpd_wake(httpd);
    MUTEX_UNLOCK(httpd->run_mutex);
}

/* GlassOS: removes what httpd_remove_known_connections marked, now and not in the next round of httpd_thread: a client
 * may send the requests that start its streams together with the one that takes over, and the end of the old streams
 * must not come after their start. Only for the callbacks of httpd_thread, which name their own connection: that one is
 * in use, and goes in the next round if it is marked too. */
void
httpd_remove_marked_connections(httpd_t *httpd, void *except) {
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (connection->connected && connection->user_data != except && httpd_is_removal_requested(httpd, connection)) {
            httpd_remove_connection(httpd, connection, 0);
        }
    }
}

void
httpd_remove_connections_by_type(httpd_t *httpd, connection_type_t type) {
    MUTEX_LOCK(httpd->run_mutex);
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];
        if (!connection->connected || connection->type != type) {
            continue;
        }
        connection->pending_remove = 1;
    }
    httpd_wake(httpd);
    MUTEX_UNLOCK(httpd->run_mutex);
}

/* GlassOS: sends as much of its responses as the client takes now. This waited until the client had taken it all, and
 * so did everybody else. Returns -1 if the connection is no longer of use. */
static int
httpd_send(httpd_t *httpd, http_connection_t *connection, const char *data, int datalen)
{
    if (datalen > 0) {
        char *unsent = realloc(connection->unsent, connection->unsent_len + datalen);
        if (!unsent) {
            return -1;
        }
        memcpy(unsent + connection->unsent_len, data, datalen);
        connection->unsent = unsent;
        connection->unsent_len += datalen;
    }
    int written = 0;
    while (written < connection->unsent_len) {
        int ret = send(connection->socket_fd, connection->unsent + written, connection->unsent_len - written, MSG_NOSIGNAL);
        if (ret == -1) {
            int sock_err = SOCKET_GET_ERROR();
            if (sock_err == SOCKET_ERRORNAME(EINTR)) {
                continue;
            } else if (httpd_would_block(sock_err)) {
                break;
            }
            logger_log(httpd->logger, LOGGER_ERR, "httpd error in sending data: %d %s",
                       sock_err, SOCKET_ERROR_STRING(sock_err));
            return -1;
        }
        written += ret;
    }
    if (written > 0) {
        connection->since = httpd_get_time();
    }
    connection->unsent_len -= written;
    if (connection->unsent_len > 0) {
        memmove(connection->unsent, connection->unsent + written, connection->unsent_len);
    } else {
        free(connection->unsent);
        connection->unsent = NULL;
    }
    return 0;
}

/* GlassOS: process and deallocate a finished request (this was in httpd_thread) */
static void
httpd_answer_request(httpd_t *httpd, http_connection_t *connection)
{
    http_response_t *response = NULL;
    // Callback the received data to raop
    httpd->callbacks.conn_request(connection->user_data, connection->request, &response);
    http_request_destroy(connection->request);
    connection->request = NULL;
    connection->served = true;
    connection->since = httpd_get_time();

    if (!response) {
        logger_log(httpd->logger, LOGGER_WARNING, "httpd didn't get response");
        httpd_remove_connection(httpd, connection, 0);
        return;
    }

    /* Get response data and datalen */
    int datalen;
    const char *data = http_response_get_data(response, &datalen);
    if (httpd_send(httpd, connection, data, datalen) == -1) {
        httpd_remove_connection(httpd, connection, 0);
    } else if (http_response_get_disconnect(response)) {
        logger_log(httpd->logger, LOGGER_INFO, "Disconnecting on software request");
        if (connection->unsent) {
            connection->close_when_sent = true;
        } else {
            httpd_remove_connection(httpd, connection, 0);
        }
    }
    http_response_destroy(response);
}

static THREAD_RETVAL
httpd_thread(void *arg)
{
    httpd_t *httpd = arg;
    char http[] = "HTTP/1.1";
    char event[] = "EVENT/1.0";
    char buffer[1024 + 1];   /* GlassOS: with room for the '\0' that is added below */
    int64_t accept_after = 0;

    bool logger_debug = (logger_get_level(httpd->logger) >= LOGGER_DEBUG);

    while (1) {
        fd_set rfds, wfds;
        struct timeval tv;
        int nfds = 0;
        int nfds_set = 0;

        MUTEX_LOCK(httpd->run_mutex);
        if (!httpd->running) {
            MUTEX_UNLOCK(httpd->run_mutex);
            break;
        }
        MUTEX_UNLOCK(httpd->run_mutex);

        /* GlassOS: this is how often the clients' timeouts are checked: the wake pipe ends the wait for anything else */
        tv.tv_sec = 1;
        tv.tv_usec = 5000;

        /* Get the correct nfds value and set rfds */
        FD_ZERO(&rfds);
        FD_ZERO(&wfds);
        FD_SET(httpd->wake_fds[0], &rfds);
        nfds = httpd->wake_fds[0]+1;
        if (httpd_get_time() >= accept_after &&
            (httpd->open_connections < httpd->max_connections || httpd_get_expendable_connection(httpd) != -1)) {
            if (httpd->server_fd4 != -1) {
                FD_SET(httpd->server_fd4, &rfds);
                if (nfds <= httpd->server_fd4) {
                    nfds = httpd->server_fd4+1;
                }
            }
            if (httpd->server_fd6 != -1) {
                FD_SET(httpd->server_fd6, &rfds);
                if (nfds <= httpd->server_fd6) {
                    nfds = httpd->server_fd6+1;
                }
            }
        }
        for (int i = 0; i < httpd->max_connections; i++) {
            int socket_fd;
            if (!httpd->connections[i].connected) {
                continue;
            }
            if (httpd_is_removal_requested(httpd, &httpd->connections[i])) {
                httpd_remove_connection(httpd, &httpd->connections[i], 0);
                continue;
            }
            socket_fd = httpd->connections[i].socket_fd;
            FD_SET(socket_fd, httpd->connections[i].unsent ? &wfds : &rfds);
            if (nfds <= socket_fd) {
                nfds = socket_fd+1;
            }
        }

        nfds_set = select(nfds, &rfds, &wfds, NULL, &tv);
        int64_t now = httpd_get_time();
        /* GlassOS: a timeout (0) goes on as well, for the clients that stopped: no socket is set then */
        if (nfds_set == -1) {
            int sock_err = SOCKET_GET_ERROR();
            if (sock_err == SOCKET_ERRORNAME(EINTR)) {
                continue;
            }
            logger_log(httpd->logger, LOGGER_ERR,
                       "httpd error in select: %d %s", sock_err, SOCKET_ERROR_STRING(sock_err));
            break;
        }

        if (FD_ISSET(httpd->wake_fds[0], &rfds)) {
            while (read(httpd->wake_fds[0], buffer, sizeof(buffer)) > 0);
        }

        /* GlassOS: a client that cannot be accepted no longer ends the server. If it is for lack of something, such as
         * file descriptors, the client is still waiting: it gets another chance in a second, not at once. */
        if (httpd->server_fd4 != -1 && FD_ISSET(httpd->server_fd4, &rfds)) {
            if (httpd_accept_connection(httpd, httpd->server_fd4, 0) == -1) {
                logger_log(httpd->logger, LOGGER_ERR, "httpd error in accept ipv4");
                accept_after = httpd_get_time() + 1000;
            }
        }
        if (httpd->server_fd6 != -1 && FD_ISSET(httpd->server_fd6, &rfds)) {
            if (httpd_accept_connection(httpd, httpd->server_fd6, 1) == -1) {
                logger_log(httpd->logger, LOGGER_ERR, "httpd error in accept ipv6");
                accept_after = httpd_get_time() + 1000;
            }
        }
        for (int i = 0; i < httpd->max_connections; i++) {
            int recv_datalen = 0;
            http_connection_t *connection = &httpd->connections[i];

            /* GlassOS: a client that another one has just taken over from has nothing more to say */
            if (!connection->connected || httpd_is_removal_requested(httpd, connection)) {
                continue;
            }
            if (!FD_ISSET(connection->socket_fd, connection->unsent ? &wfds : &rfds)) {
                httpd_remove_if_stalled(httpd, connection, now);
                continue;
            }
            if (connection->unsent) {
                if (httpd_send(httpd, connection, NULL, 0) == -1 ||
                    (!connection->unsent && connection->close_when_sent)) {
                    httpd_remove_connection(httpd, connection, 0);
                }
                continue;
            }

            logger_log(httpd->logger, LOGGER_DEBUG, "httpd receiving on socket %d, connection %d",
                       connection->socket_fd, i);
            if (logger_debug) {
                logger_log(httpd->logger, LOGGER_DEBUG,"\nhttpd: current connections:");
                for (int i = 0; i < httpd->max_connections; i++) {
                    http_connection_t *connection = &httpd->connections[i];
                    if (!connection->connected || !connection->socket_fd) {
                        continue;
                    }
                    if (!FD_ISSET(connection->socket_fd, &rfds)) {
                        logger_log(httpd->logger, LOGGER_DEBUG, "connection %d type %d socket %d  conn %p %s", i,
                                   connection->type, connection->socket_fd,
                                   connection->user_data, typename [connection->type]);
                    } else {
                        logger_log(httpd->logger, LOGGER_DEBUG, "connection %d type %d socket %d  conn %p %s ACTIVE CONNECTION",
                                   i, connection->type, connection->socket_fd, connection->user_data, typename [connection->type]);
                    }
                }
                logger_log(httpd->logger, LOGGER_DEBUG, " ");
            }
            /* GlassOS: the bytes that were kept last time come first, see below */
            int start_len = connection->start_len;
            memcpy(buffer, connection->start, start_len);
            int ret = recv(connection->socket_fd, buffer + start_len, sizeof(buffer) - 1 - start_len, 0);
            if (ret == 0) {
                logger_log(httpd->logger, LOGGER_DEBUG, "client closed connection on socket %d",
                           connection->socket_fd);
                httpd_remove_connection(httpd, connection, 0);
                continue;
            } else if (ret == -1) {
                int sock_err = SOCKET_GET_ERROR();
                if (!httpd_would_block(sock_err)) {
                    httpd_remove_connection(httpd, connection, sock_err);
                }
                continue;
            }
            recv_datalen = start_len + ret;
            connection->start_len = 0;
            if (connection->served) {
                connection->since = httpd_get_time();
            }

            /* GlassOS: a client may send its next request without waiting for the response: what comes after the end of
             * a request belongs to the next one. */
            int used = 0;
            while (used < recv_datalen && connection->connected && !connection->close_when_sent) {
                const char *data = buffer + used;
                int datalen = recv_datalen - used;

                /* If not in the middle of request, allocate one */
                if (!connection->request) {
                    /* reverse-http responses from the client must not be sent to the llhttp parser:
                     * such messages start with "HTTP/1.1" (or sometimes with "EVENT/1.0")  */
                    /* GlassOS: until there are 8 bytes to tell, they are kept; this waited for them here */
                    if (datalen < (int) sizeof(connection->start)) {
                        memcpy(connection->start, data, datalen);
                        connection->start_len = datalen;
                        break;
                    }
                    connection->request = http_request_init();
                    if (!connection->request) {
                        httpd_remove_connection(httpd, connection, 0);
                        break;
                    }
                    logger_log(httpd->logger, LOGGER_DEBUG, "new request, connection %d, socket %d type %s",
                               i, connection->socket_fd, typename [connection->type]);
                    if (!memcmp(data, http, 8) || !memcmp(data, event, 8)) {
                        http_request_set_reverse(connection->request);
                    }
                }
                if (http_request_is_reverse(connection->request)) {
                    /* this is a response from the client to a
                     * GET /event reverse HTTP request from the server */
                    if (logger_debug) {
                        buffer[recv_datalen] = '\0';
                        logger_log(httpd->logger, LOGGER_INFO, "<<<< received response from client"
                                   " (reversed HTTP = \"PTTH/1.0\") connection"
                                   " on socket %d:\n%s\n", connection->socket_fd, data);
                    }
                    break;
                }

                /* Parse HTTP request from data read from connection */
                used += http_request_add_data(connection->request, data, datalen);
                if (http_request_has_error(connection->request)) {
                    char *text = utils_data_to_text(data, datalen);
                    logger_log(httpd->logger, LOGGER_ERR, "httpd error in parsing: %s\n%s\n%s",
                               http_request_get_error_name(connection->request),
                               http_request_get_error_description(connection->request),
                               text ? text : "");
                    free (text);
                    httpd_remove_connection(httpd, connection, 0);
                    break;
                }
                if (!http_request_is_complete(connection->request)) {
                    logger_log(httpd->logger, LOGGER_DEBUG, "Request not complete, waiting for more data...");
                    break;
                }

                /* If request is finished, process and deallocate */
                if (logger_debug) {
                    const char *method = http_request_get_method(connection->request);
                    const char *url = http_request_get_url(connection->request);
                    const char *protocol = http_request_get_protocol(connection->request);
                    logger_log(httpd->logger, LOGGER_INFO, "httpd request received on socket %d, "
                               "connection %d, method = %s, url = %s, protocol = %s",
                               connection->socket_fd, i, method, url, protocol);
                }
                httpd_answer_request(httpd, connection);
            }
            /* GlassOS: a first request that comes a few bytes at a time does not get longer than others */
            if (connection->connected) {
                httpd_remove_if_stalled(httpd, connection, now);
            }
        }
    }

    /* Remove all connections that are still connected */
    for (int i = 0; i < httpd->max_connections; i++) {
        http_connection_t *connection = &httpd->connections[i];

        if (!connection->connected) {
            continue;
        }
        logger_log(httpd->logger, LOGGER_INFO, "Removing connection for socket %d", connection->socket_fd);
        httpd_remove_connection(httpd, connection, 0);
    }

    /* Close server sockets since they are not used any more */
    if (httpd->server_fd4 != -1) {
        shutdown(httpd->server_fd4, SHUT_RDWR);
        CLOSESOCKET(httpd->server_fd4);
        httpd->server_fd4 = -1;
    }
    if (httpd->server_fd6 != -1) {
        shutdown(httpd->server_fd6, SHUT_RDWR);
        CLOSESOCKET(httpd->server_fd6);
        httpd->server_fd6 = -1;
    }

    // Ensure running reflects the actual state
    MUTEX_LOCK(httpd->run_mutex);
    httpd->running = 0;
    MUTEX_UNLOCK(httpd->run_mutex);

    logger_log(httpd->logger, LOGGER_DEBUG, "Exiting httpd thread");

    return 0;
}

int
httpd_start(httpd_t *httpd, unsigned short *port)
{
    /* How many connection attempts are kept in queue */
    int backlog = 5;

    assert(httpd);
    assert(port);

    MUTEX_LOCK(httpd->run_mutex);
    if (httpd->running || !httpd->joined) {
        MUTEX_UNLOCK(httpd->run_mutex);
        return 0;
    }

    /* GlassOS: what is open is closed again when the start fails, see below */
    int error = -1;
    if (pipe(httpd->wake_fds) == -1) {
        logger_log(httpd->logger, LOGGER_ERR, "Error initialising pipe %d", SOCKET_GET_ERROR());
        httpd->wake_fds[0] = -1;
        httpd->wake_fds[1] = -1;
        goto start_failed;
    }
    if (httpd_prepare_socket(httpd->wake_fds[0]) == -1 || httpd_prepare_socket(httpd->wake_fds[1]) == -1) {
        logger_log(httpd->logger, LOGGER_ERR, "Error initialising pipe %d", SOCKET_GET_ERROR());
        goto start_failed;
    }

    httpd->server_fd4 = netutils_init_socket(port, 0, 0);
    if (httpd->server_fd4 == -1 || httpd_prepare_socket(httpd->server_fd4) == -1) {
        logger_log(httpd->logger, LOGGER_ERR, "Error initialising socket %d", SOCKET_GET_ERROR());
        goto start_failed;
    }
    httpd->server_fd6 = netutils_init_socket(port, 1, 0);
        if (httpd->server_fd6 == -1) {
            logger_log(httpd->logger, LOGGER_WARNING, "Error initialising IPv6 socket %d", SOCKET_GET_ERROR());
            logger_log(httpd->logger, LOGGER_WARNING, "Continuing without IPv6 support");
        }

    error = -2;
    if (httpd->server_fd4 != -1 && listen(httpd->server_fd4, backlog) == -1) {
        logger_log(httpd->logger, LOGGER_ERR, "Error listening to IPv4 socket");
        goto start_failed;
    }
    if (httpd->server_fd6 != -1 &&
        (httpd_prepare_socket(httpd->server_fd6) == -1 || listen(httpd->server_fd6, backlog) == -1)) {
        logger_log(httpd->logger, LOGGER_ERR, "Error listening to IPv6 socket");
        goto start_failed;
    }
    logger_log(httpd->logger, LOGGER_INFO, "Initialized server socket(s)");

    /* Set values correctly and create new thread */
    httpd->running = 1;
    httpd->joined = 0;
    THREAD_CREATE(httpd->thread, httpd_thread, httpd);
    if (!httpd->thread) {
        logger_log(httpd->logger, LOGGER_ERR, "Error creating the httpd thread");
        httpd->running = 0;
        httpd->joined = 1;
        error = -3;
        goto start_failed;
    }
    MUTEX_UNLOCK(httpd->run_mutex);

    return 1;

 start_failed:
    if (httpd->server_fd4 != -1) {
        CLOSESOCKET(httpd->server_fd4);
        httpd->server_fd4 = -1;
    }
    if (httpd->server_fd6 != -1) {
        CLOSESOCKET(httpd->server_fd6);
        httpd->server_fd6 = -1;
    }
    httpd_close_wake_fds(httpd);
    MUTEX_UNLOCK(httpd->run_mutex);
    return error;
}

int
httpd_is_running(httpd_t *httpd)
{
    int running;

    assert(httpd);

    MUTEX_LOCK(httpd->run_mutex);
    running = httpd->running || !httpd->joined;
    MUTEX_UNLOCK(httpd->run_mutex);

    return running;
}

/* GlassOS: also joins a thread that has ended by itself, and does not wait for the end of its select() */
void
httpd_stop(httpd_t *httpd)
{
    if (!httpd) {
        return;
    }

    MUTEX_LOCK(httpd->run_mutex);
    if (httpd->joined) {
        MUTEX_UNLOCK(httpd->run_mutex);
        return;
    }
    httpd->running = 0;
    httpd_wake(httpd);
    MUTEX_UNLOCK(httpd->run_mutex);

    THREAD_JOIN(httpd->thread);

    MUTEX_LOCK(httpd->run_mutex);
    httpd->joined = 1;
    httpd_close_wake_fds(httpd);
    MUTEX_UNLOCK(httpd->run_mutex);
}
