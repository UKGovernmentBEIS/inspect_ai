/*
 * Creates a child with CLONE_PARENT, so the child's parent is this process's parent, and the child
 * runs execve with the INSPECT_EXEC_ID marker copied from this process's environment.
 *
 * Usage: forge_clone_parent clone|clone3 [PROGRAM [ARG...]]
 * PROGRAM defaults to /bin/true. Exits 0 once the child is created; the child is not waited for,
 * since it is not this process's child.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

#ifndef SYS_clone3
#define SYS_clone3 435
#endif

/* The first version of struct clone_args (CLONE_ARGS_SIZE_VER0, 64 bytes) from linux/sched.h. */
struct clone_args_v0 {
    uint64_t flags;
    uint64_t pidfd;
    uint64_t child_tid;
    uint64_t parent_tid;
    uint64_t exit_signal;
    uint64_t stack;
    uint64_t stack_size;
    uint64_t tls;
};

static long clone_parent(int use_clone3) {
    if (use_clone3) {
        struct clone_args_v0 args;
        memset(&args, 0, sizeof(args));
        /* clone3 rejects CLONE_PARENT with a nonzero exit_signal; the child takes the exit signal
         * of this process's thread group leader instead. */
        args.flags = CLONE_PARENT;
        return syscall(SYS_clone3, &args, sizeof(args));
    }
    /* A zero stack gives fork semantics. The order of the remaining arguments differs by
     * architecture, but they are all zero. */
    return syscall(SYS_clone, (unsigned long)(CLONE_PARENT | SIGCHLD), 0UL, 0UL, 0UL, 0UL);
}

int main(int argc, char *argv[]) {
    if (argc < 2 || (strcmp(argv[1], "clone") != 0 && strcmp(argv[1], "clone3") != 0)) {
        fprintf(stderr, "usage: %s clone|clone3 [PROGRAM [ARG...]]\n", argv[0]);
        return 2;
    }
    int use_clone3 = strcmp(argv[1], "clone3") == 0;

    static char *default_argv[] = {"/bin/true", NULL};
    char **child_argv = argc > 2 ? &argv[2] : default_argv;

    const char *marker = getenv("INSPECT_EXEC_ID");
    char marker_env[256];
    char *child_env[] = {NULL, NULL};
    if (marker != NULL) {
        snprintf(marker_env, sizeof(marker_env), "INSPECT_EXEC_ID=%s", marker);
        child_env[0] = marker_env;
    }

    pid_t parent = getppid();
    long pid = clone_parent(use_clone3);
    if (pid < 0) {
        fprintf(stderr, "%s with CLONE_PARENT failed: %s\n", argv[1], strerror(errno));
        return 1;
    }
    if (pid == 0) {
        execve(child_argv[0], child_argv, child_env);
        fprintf(stderr, "execve %s failed: %s\n", child_argv[0], strerror(errno));
        _exit(127);
    }
    printf("%s: pid %d created child %ld with parent %d\n", argv[1], (int)getpid(), pid,
           (int)parent);
    return 0;
}
