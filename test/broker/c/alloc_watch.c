/*
 * Interpose allocator entry points so a test can see the size the broker
 * asks for. Allocations at or above ALLOC_WATCH_LIMIT are appended to
 * ALLOC_WATCH_LOG. The real allocator still runs, so the broker keeps any
 * buffer it requested.
 */
#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static void *(*real_malloc)(size_t) = NULL;
static void *(*real_calloc)(size_t, size_t) = NULL;
static void *(*real_realloc)(void *, size_t) = NULL;
static void (*real_free)(void *) = NULL;

static int initializing = 0;
static char scratch[8 * 1024 * 1024];
static size_t scratch_used = 0;

static size_t watch_limit = SIZE_MAX;
static int log_fd = -1;

static int in_scratch(const void *ptr)
{
	return ptr >= (const void *)scratch
			&& ptr < (const void *)(scratch + sizeof(scratch));
}

static void *scratch_alloc(size_t size)
{
	size_t aligned;

	if(size == 0){
		size = 1;
	}
	aligned = (size + 15u) & ~(size_t)15u;
	if(scratch_used + aligned > sizeof(scratch)){
		return NULL;
	}
	void *ptr = scratch + scratch_used;
	scratch_used += aligned;
	return ptr;
}

static void resolve_real(void)
{
	const char *limit;
	const char *path;

	if(real_malloc){
		return;
	}
	initializing = 1;
	real_malloc = dlsym(RTLD_NEXT, "malloc");
	real_calloc = dlsym(RTLD_NEXT, "calloc");
	real_realloc = dlsym(RTLD_NEXT, "realloc");
	real_free = dlsym(RTLD_NEXT, "free");
	limit = getenv("ALLOC_WATCH_LIMIT");
	if(limit && limit[0]){
		watch_limit = (size_t)strtoull(limit, NULL, 10);
	}
	path = getenv("ALLOC_WATCH_LOG");
	if(path && path[0]){
		log_fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
	}
	initializing = 0;
}

static void note(const char *kind, size_t size)
{
	char buf[128];
	int len;

	if(log_fd < 0 || size < watch_limit){
		return;
	}
	len = snprintf(buf, sizeof(buf), "alloc %s %zu\n", kind, size);
	if(len > 0){
		ssize_t wrote = write(log_fd, buf, (size_t)len);
		(void)wrote;
	}
}

void *malloc(size_t size)
{
	if(initializing || !real_malloc){
		if(!initializing){
			resolve_real();
		}
		if(initializing || !real_malloc){
			return scratch_alloc(size);
		}
	}
	note("malloc", size);
	return real_malloc(size);
}

void *calloc(size_t nmemb, size_t size)
{
	size_t total;

	if(nmemb != 0 && size > SIZE_MAX / nmemb){
		total = SIZE_MAX;
	}else{
		total = nmemb * size;
	}
	if(initializing || !real_calloc){
		void *ptr;
		if(!initializing){
			resolve_real();
		}
		if(initializing || !real_calloc){
			ptr = scratch_alloc(total == SIZE_MAX ? 0 : total);
			if(ptr && total != SIZE_MAX){
				memset(ptr, 0, total);
			}
			return ptr;
		}
	}
	note("calloc", total);
	if(total == SIZE_MAX){
		errno = ENOMEM;
		return NULL;
	}
	return real_calloc(nmemb, size);
}

void *realloc(void *ptr, size_t size)
{
	if(in_scratch(ptr)){
		void *fresh = malloc(size);
		if(fresh && ptr){
			memcpy(fresh, ptr, size);
		}
		return fresh;
	}
	if(initializing || !real_realloc){
		if(!initializing){
			resolve_real();
		}
		if(initializing || !real_realloc){
			return scratch_alloc(size);
		}
	}
	note("realloc", size);
	return real_realloc(ptr, size);
}

void free(void *ptr)
{
	if(!ptr || in_scratch(ptr)){
		return;
	}
	if(!real_free){
		resolve_real();
	}
	if(real_free){
		real_free(ptr);
	}
}
