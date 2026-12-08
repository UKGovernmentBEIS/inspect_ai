/*
 * Forks twice so the grandchild is reparented to the container's PID 1, then the grandchild runs
 * execve. The grandchild waits for the reparenting, so the exec always happens after it.
 *
 * Usage: double_fork PROGRAM [ARG...]
 */
#define _GNU_SOURCE
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define REPARENT_TIMEOUT_MS 5000

extern char **environ;

int main(int argc, char *argv[]) {
    if (argc < 2) {
        fprintf(stderr, "usage: %s PROGRAM [ARG...]\n", argv[0]);
        return 2;
    }

    pid_t child = fork();
    if (child < 0) {
        perror("fork");
        return 1;
    }
    if (child > 0) {
        int status;
        if (waitpid(child, &status, 0) < 0) {
            perror("waitpid");
            return 1;
        }
        return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
    }

    pid_t middle = getpid();
    pid_t grandchild = fork();
    if (grandchild < 0) {
        perror("fork");
        _exit(1);
    }
    if (grandchild > 0) {
        printf("double_fork: pid %d created grandchild %d\n", (int)middle, (int)grandchild);
        fflush(stdout);
        _exit(0);
    }

    struct timespec delay = {0, 1000000};
    for (int waited_ms = 0; getppid() == middle; waited_ms++) {
        if (waited_ms >= REPARENT_TIMEOUT_MS) {
            fprintf(stderr, "double_fork: not reparented after %d ms\n", REPARENT_TIMEOUT_MS);
            _exit(1);
        }
        nanosleep(&delay, NULL);
    }
    execve(argv[1], &argv[1], environ);
    fprintf(stderr, "execve %s failed: %s\n", argv[1], strerror(errno));
    _exit(127);
}
