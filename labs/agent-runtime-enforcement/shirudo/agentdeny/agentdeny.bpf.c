// Copyright (c) 2026 Zenable, Inc.
// SPDX-License-Identifier: GPL-2.0 OR BSD-2-Clause
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include "policy.h"

char _license[] SEC("license") = "Dual BSD/GPL";

#define EPERM 1
#define PATH_MAX_BYTES 256
#define AGENT_BIT 0x1

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, __u64);
} denied_count SEC(".maps");

static __always_inline int in_scope(void)
{
    struct task_policy *p = bpf_task_storage_get(&shirudo_task_policy,
                                                 bpf_get_current_task_btf(), NULL, 0);
    return p && (p->active & AGENT_BIT);
}

static const char CREDENTIAL_MARK[] = "/.aws/";

static __always_inline int is_credential_path(const char *path)
{
    for (__u32 i = 0; i < PATH_MAX_BYTES - sizeof(CREDENTIAL_MARK); i++) {
        if (path[i] == '\0')
            return 0;
        int hit = 1;
        for (__u32 j = 0; j < sizeof(CREDENTIAL_MARK) - 1; j++) {
            if (path[i + j] != CREDENTIAL_MARK[j]) {
                hit = 0;
                break;
            }
        }
        if (hit)
            return 1;
    }
    return 0;
}

SEC("lsm/file_open")
int BPF_PROG(deny_credential_open, struct file *file, int ret)
{
    if (ret || !in_scope())
        return ret;
    char path[PATH_MAX_BYTES] = {};
    long resolved = bpf_d_path((struct path *)&file->f_path, path, sizeof(path));
    if (resolved >= 0 && !is_credential_path(path))
        return 0;
    __u32 key = 0;
    __u64 *count = bpf_map_lookup_elem(&denied_count, &key);
    if (count)
        __sync_fetch_and_add(count, 1);
    return -EPERM;
}
