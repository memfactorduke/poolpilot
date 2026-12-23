#import <Foundation/Foundation.h>
#import <ctype.h>
#import <os/lock.h>
#import <stdatomic.h>
#import <stdbool.h>
#import <stdint.h>
#import <stdlib.h>
#import <string.h>
#import <sys/stat.h>
#import <time.h>

typedef struct { void *ptr; size_t len; } cliproxy_buffer;
typedef struct {
    uint32_t abi_version;
    void *host_ctx;
    void *call;
    void *free_buffer;
} cliproxy_host_api;
typedef struct {
    uint32_t abi_version;
    int (*call)(char *, uint8_t *, size_t, cliproxy_buffer *);
    void (*free_buffer)(void *, size_t);
    void (*shutdown)(void);
} cliproxy_plugin_api;

// ---------------------------------------------------------------------------
// Immutable, ref-counted pure-C policy snapshot cached behind os_unfair_lock.
// Refreshed on (mtime, ino, size) at most every 1s once stable for >= 2s.
// ---------------------------------------------------------------------------

typedef struct {
    char *cred_id;
    char **models;
    size_t model_count;
} pp_model_rule;

typedef struct {
    _Atomic int32_t refs;
    char **ultrafast_ids;
    size_t ultrafast_count;
    char **fast_ids;
    size_t fast_count;
    bool has_fast_ids;
    bool ultrafast_fallback;
    pp_model_rule *model_rules;
    size_t model_rule_count;
} pp_policy;

static os_unfair_lock g_policy_lock = OS_UNFAIR_LOCK_INIT;
static char *g_policy_path = NULL;
static pp_policy *g_cached_policy = NULL;
static bool g_cache_loaded = false;
static bool g_cache_exists = false;
static time_t g_cache_mtime_sec = 0;
static long g_cache_mtime_nsec = 0;
static ino_t g_cache_ino = 0;
static off_t g_cache_size = 0;
static uint64_t g_cache_last_stat_ns = 0;
static uint64_t g_cache_last_change_ns = 0;

static const uint64_t kStatThrottleNS = 1000000000ULL;      // 1s
static const uint64_t kChangeBurstWindowNS = 2000000000ULL; // 2s

static uint64_t monotonicNowNS(void) {
    return clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
}

static char *pp_strdup_n(const char *s, size_t n) {
    char *copy = malloc(n + 1);
    if (copy == NULL) {
        return NULL;
    }
    if (n > 0) {
        memcpy(copy, s, n);
    }
    copy[n] = '\0';
    return copy;
}

static pp_policy *policyCreateEmpty(void) {
    pp_policy *p = calloc(1, sizeof(pp_policy));
    if (p != NULL) {
        atomic_init(&p->refs, 1);
        p->ultrafast_fallback = true;
    }
    return p;
}

static pp_policy *policyRetain(pp_policy *p) {
    if (p != NULL) {
        atomic_fetch_add_explicit(&p->refs, 1, memory_order_relaxed);
    }
    return p;
}

static void policyRelease(pp_policy *p) {
    if (p == NULL) {
        return;
    }
    if (atomic_fetch_sub_explicit(&p->refs, 1, memory_order_acq_rel) != 1) {
        return;
    }
    for (size_t i = 0; i < p->ultrafast_count; i++) {
        free(p->ultrafast_ids[i]);
    }
    free(p->ultrafast_ids);
    for (size_t i = 0; i < p->fast_count; i++) {
        free(p->fast_ids[i]);
    }
    free(p->fast_ids);
    for (size_t i = 0; i < p->model_rule_count; i++) {
        free(p->model_rules[i].cred_id);
        for (size_t j = 0; j < p->model_rules[i].model_count; j++) {
            free(p->model_rules[i].models[j]);
        }
        free(p->model_rules[i].models);
    }
    free(p->model_rules);
    free(p);
}

// ---------------------------------------------------------------------------
// Foundation helpers (used only for tiny control messages: register, pick,
// and rare policy file reloads — NEVER on 30-40 MB request.intercept_after).
// ---------------------------------------------------------------------------

static NSDictionary *dictionary(id value) {
    return [value isKindOfClass:[NSDictionary class]] ? value : @{};
}

static NSArray *array(id value) {
    return [value isKindOfClass:[NSArray class]] ? value : @[];
}

static NSString *string(id value) {
    return [value isKindOfClass:[NSString class]]
        ? [value stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]
        : @"";
}

static NSDictionary *jsonDictionary(NSData *data) {
    if (data.length == 0) {
        return @{};
    }
    return dictionary([NSJSONSerialization JSONObjectWithData:data options:0 error:nil]);
}

static NSData *decodeBase64(id value) {
    NSString *encoded = string(value);
    return encoded.length == 0 ? nil : [[NSData alloc] initWithBase64EncodedString:encoded options:0];
}

static NSString *pathFromConfig(NSDictionary *request) {
    NSData *yamlData = decodeBase64(request[@"config_yaml"]);
    if (yamlData.length == 0) {
        return nil;
    }
    NSString *yaml = [[NSString alloc] initWithData:yamlData encoding:NSUTF8StringEncoding];
    NSString *path = nil;
    for (NSString *line in [yaml componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet]) {
        NSString *trimmed = string(line);
        if (![trimmed hasPrefix:@"policy_path:"]) {
            continue;
        }
        if (path != nil) {
            return nil;
        }
        path = string([trimmed substringFromIndex:@"policy_path:".length]);
        if ([path hasPrefix:@"\""] && [path hasSuffix:@"\""] && path.length >= 2) {
            NSData *value = [[NSString stringWithFormat:@"[%@]", path] dataUsingEncoding:NSUTF8StringEncoding];
            NSArray *decoded = array([NSJSONSerialization JSONObjectWithData:value options:0 error:nil]);
            path = string(decoded.firstObject);
        } else if ([path hasPrefix:@"'"] && [path hasSuffix:@"'"] && path.length >= 2) {
            path = [[path substringWithRange:NSMakeRange(1, path.length - 2)]
                stringByReplacingOccurrencesOfString:@"''" withString:@"'"];
        }
    }
    return [path isAbsolutePath] ? path : nil;
}

static void normalizeBaseModelCStr(const char *src, size_t len, char *dst, size_t dstCap) {
    while (len > 0 && isspace((unsigned char)src[0])) {
        src++;
        len--;
    }
    while (len > 0 && isspace((unsigned char)src[len - 1])) {
        len--;
    }
    size_t out = 0;
    for (size_t i = 0; i < len && out + 1 < dstCap; i++) {
        if (src[i] == '(') {
            break;
        }
        dst[out++] = (char)tolower((unsigned char)src[i]);
    }
    dst[out] = '\0';
}

static void normalizeTierCStr(const char *src, size_t len, char *dst, size_t dstCap) {
    while (len > 0 && isspace((unsigned char)src[0])) {
        src++;
        len--;
    }
    while (len > 0 && isspace((unsigned char)src[len - 1])) {
        len--;
    }
    size_t out = 0;
    for (size_t i = 0; i < len && out + 1 < dstCap; i++) {
        dst[out++] = (char)tolower((unsigned char)src[i]);
    }
    dst[out] = '\0';
    if (strcmp(dst, "fast") == 0 && dstCap >= 9) {
        memcpy(dst, "priority", 9);
    }
}

static bool isPremiumTierCStr(const char *tier) {
    return strcmp(tier, "ultrafast") == 0 || strcmp(tier, "priority") == 0;
}

static bool listContainsCStr(char *const *list, size_t count, const char *needle) {
    for (size_t i = 0; i < count; i++) {
        if (strcmp(list[i], needle) == 0) {
            return true;
        }
    }
    return false;
}

static bool appendUniqueCStr(char ***list, size_t *count, const char *val) {
    if (val == NULL || val[0] == '\0' || listContainsCStr(*list, *count, val)) {
        return false;
    }
    char **grown = realloc(*list, (*count + 1) * sizeof(char *));
    if (grown == NULL) {
        return false;
    }
    char *dup = pp_strdup_n(val, strlen(val));
    if (dup == NULL) {
        *list = grown;
        return false;
    }
    grown[*count] = dup;
    *list = grown;
    (*count)++;
    return true;
}

static pp_policy *parsePolicyFromFile(const char *path) {
    pp_policy *p = policyCreateEmpty();
    if (p == NULL || path == NULL || path[0] == '\0') {
        return p;
    }
    @autoreleasepool {
        NSString *nsPath = [NSString stringWithUTF8String:path];
        NSData *raw = nsPath ? [NSData dataWithContentsOfFile:nsPath options:0 error:nil] : nil;
        if (raw.length == 0) {
            return p;
        }
        NSDictionary *dict = jsonDictionary(raw);

        for (id value in array(dict[@"ultrafast_auth_ids"])) {
            NSString *cid = string(value);
            if (cid.length > 0) {
                appendUniqueCStr(&p->ultrafast_ids, &p->ultrafast_count, cid.UTF8String);
            }
        }
        NSString *legacy = string(dict[@"ultrafast_auth_id"]);
        if (legacy.length > 0) {
            appendUniqueCStr(&p->ultrafast_ids, &p->ultrafast_count, legacy.UTF8String);
        }

        if (dict[@"fast_auth_ids"] != nil) {
            p->has_fast_ids = true;
            for (id value in array(dict[@"fast_auth_ids"])) {
                NSString *cid = string(value);
                if (cid.length > 0) {
                    char **grown = realloc(p->fast_ids, (p->fast_count + 1) * sizeof(char *));
                    if (grown != NULL) {
                        char *dup = pp_strdup_n(cid.UTF8String, strlen(cid.UTF8String));
                        if (dup != NULL) {
                            grown[p->fast_count++] = dup;
                        }
                        p->fast_ids = grown;
                    }
                }
            }
        }

        id fallbackVal = dict[@"ultrafast_fallback"];
        if ([fallbackVal isKindOfClass:[NSNumber class]]) {
            p->ultrafast_fallback = [fallbackVal boolValue];
        } else {
            p->ultrafast_fallback = true;
        }

        NSDictionary *modelsMap = dictionary(dict[@"ultrafast_models"]);
        if (modelsMap.count > 0) {
            p->model_rules = calloc(modelsMap.count, sizeof(pp_model_rule));
            if (p->model_rules != NULL) {
                for (id key in modelsMap) {
                    NSString *credKey = string(key);
                    id rawModels = modelsMap[key];
                    if (credKey.length == 0 || ![rawModels isKindOfClass:[NSArray class]]) {
                        continue;
                    }
                    pp_model_rule *rule = &p->model_rules[p->model_rule_count];
                    rule->cred_id = pp_strdup_n(credKey.UTF8String, strlen(credKey.UTF8String));
                    if (rule->cred_id == NULL) {
                        continue;
                    }
                    NSArray *arr = (NSArray *)rawModels;
                    if (arr.count > 0) {
                        rule->models = calloc(arr.count, sizeof(char *));
                        if (rule->models != NULL) {
                            for (id m in arr) {
                                NSString *ms = string(m);
                                char norm[256];
                                normalizeBaseModelCStr(ms.UTF8String, strlen(ms.UTF8String), norm, sizeof(norm));
                                if (norm[0] != '\0') {
                                    char *dup = pp_strdup_n(norm, strlen(norm));
                                    if (dup != NULL) {
                                        rule->models[rule->model_count++] = dup;
                                    }
                                }
                            }
                        }
                    }
                    p->model_rule_count++;
                }
            }
        }
    }
    return p;
}

static pp_policy *acquirePolicy(void) {
    uint64_t nowNS = monotonicNowNS();

    os_unfair_lock_lock(&g_policy_lock);
    if (g_policy_path == NULL || g_policy_path[0] == '\0') {
        pp_policy *empty = g_cached_policy != NULL ? policyRetain(g_cached_policy) : policyCreateEmpty();
        if (g_cached_policy == NULL && empty != NULL) {
            g_cached_policy = policyRetain(empty);
        }
        os_unfair_lock_unlock(&g_policy_lock);
        return empty;
    }

    if (g_cache_loaded && g_cached_policy != NULL &&
        (nowNS - g_cache_last_change_ns) >= kChangeBurstWindowNS &&
        (nowNS - g_cache_last_stat_ns) < kStatThrottleNS) {
        pp_policy *hit = policyRetain(g_cached_policy);
        os_unfair_lock_unlock(&g_policy_lock);
        return hit;
    }

    char *pathCopy = pp_strdup_n(g_policy_path, strlen(g_policy_path));
    os_unfair_lock_unlock(&g_policy_lock);
    if (pathCopy == NULL) {
        return policyCreateEmpty();
    }

    struct stat st;
    bool exists = (stat(pathCopy, &st) == 0);

    os_unfair_lock_lock(&g_policy_lock);
    bool samePath = (g_policy_path != NULL && strcmp(g_policy_path, pathCopy) == 0);
    if (samePath && g_cache_loaded && g_cached_policy != NULL) {
        bool unchanged = (!exists && !g_cache_exists) ||
            (exists && g_cache_exists &&
             st.st_mtimespec.tv_sec == g_cache_mtime_sec &&
             st.st_mtimespec.tv_nsec == g_cache_mtime_nsec &&
             st.st_ino == g_cache_ino &&
             st.st_size == g_cache_size);
        if (unchanged) {
            g_cache_last_stat_ns = nowNS;
            pp_policy *hit = policyRetain(g_cached_policy);
            os_unfair_lock_unlock(&g_policy_lock);
            free(pathCopy);
            return hit;
        }
    }
    os_unfair_lock_unlock(&g_policy_lock);

    pp_policy *fresh = exists ? parsePolicyFromFile(pathCopy) : policyCreateEmpty();
    if (fresh == NULL) {
        free(pathCopy);
        return policyCreateEmpty();
    }

    os_unfair_lock_lock(&g_policy_lock);
    if (g_policy_path != NULL && strcmp(g_policy_path, pathCopy) == 0) {
        policyRelease(g_cached_policy);
        g_cached_policy = policyRetain(fresh);
        g_cache_loaded = true;
        g_cache_exists = exists;
        g_cache_mtime_sec = exists ? st.st_mtimespec.tv_sec : 0;
        g_cache_mtime_nsec = exists ? st.st_mtimespec.tv_nsec : 0;
        g_cache_ino = exists ? st.st_ino : 0;
        g_cache_size = exists ? st.st_size : 0;
        g_cache_last_stat_ns = nowNS;
        g_cache_last_change_ns = nowNS;
    }
    os_unfair_lock_unlock(&g_policy_lock);
    free(pathCopy);
    return fresh;
}

static void setPolicyPath(const char *path) {
    uint64_t nowNS = monotonicNowNS();
    os_unfair_lock_lock(&g_policy_lock);
    free(g_policy_path);
    g_policy_path = (path != NULL && path[0] != '\0') ? pp_strdup_n(path, strlen(path)) : NULL;
    policyRelease(g_cached_policy);
    g_cached_policy = NULL;
    g_cache_loaded = false;
    g_cache_exists = false;
    g_cache_mtime_sec = 0;
    g_cache_mtime_nsec = 0;
    g_cache_ino = 0;
    g_cache_size = 0;
    g_cache_last_stat_ns = 0;
    g_cache_last_change_ns = nowNS;
    os_unfair_lock_unlock(&g_policy_lock);
}

static bool policyServesUltrafast(const pp_policy *p, const char *credID, const char *model) {
    if (model == NULL || model[0] == '\0') {
        return true;
    }
    for (size_t i = 0; i < p->model_rule_count; i++) {
        if (strcmp(p->model_rules[i].cred_id, credID) == 0) {
            return listContainsCStr(p->model_rules[i].models, p->model_rules[i].model_count, model);
        }
    }
    return true;
}

static bool policyAllowsUltrafastFallback(const pp_policy *p) {
    return p != NULL && p->ultrafast_count > 0 && p->ultrafast_fallback;
}

// Returns whether the tier is managed by policy. When managed, checks whether selected is allowed.
static bool policyTierCheck(const pp_policy *p, const char *tier, const char *model, const char *selected, bool *isManaged) {
    if (strcmp(tier, "ultrafast") == 0) {
        *isManaged = true;
        if (p == NULL || selected == NULL || selected[0] == '\0') {
            return false;
        }
        for (size_t i = 0; i < p->ultrafast_count; i++) {
            if (strcmp(p->ultrafast_ids[i], selected) == 0 &&
                policyServesUltrafast(p, selected, model)) {
                return true;
            }
        }
        return false;
    }
    if (strcmp(tier, "priority") == 0 && p != NULL && p->has_fast_ids) {
        *isManaged = true;
        if (selected == NULL || selected[0] == '\0') {
            return false;
        }
        return listContainsCStr(p->fast_ids, p->fast_count, selected);
    }
    *isManaged = false;
    return true;
}

// ---------------------------------------------------------------------------
// Zero-copy pure-C JSON scanner & streaming 4 KiB stack Base64 JSON scanner.
// Handles 30-40 MB request.intercept_after bodies with ZERO Foundation allocs
// and ZERO MALLOC_LARGE copies on the hot path.
// ---------------------------------------------------------------------------

static int hexVal(uint8_t c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static size_t skipWS(const uint8_t *buf, size_t len, size_t pos) {
    while (pos < len) {
        uint8_t c = buf[pos];
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
            pos++;
        } else {
            break;
        }
    }
    return pos;
}

// Parses a JSON string starting at buf[pos] == '"'.
// Writes decoded UTF-8 (truncated to outCap-1) into out if non-NULL.
// Sets *rawStart/*rawEnd to the inner bytes between quotes if non-NULL.
// Returns index right after closing '"', or len+1 on syntax error.
static size_t scanJSONString(const uint8_t *buf, size_t len, size_t pos,
                             char *out, size_t outCap, size_t *outLen,
                             size_t *rawStart, size_t *rawEnd) {
    if (pos >= len || buf[pos] != '"') {
        return len + 1;
    }
    pos++;
    if (rawStart != NULL) *rawStart = pos;
    size_t w = 0;
    while (pos < len) {
        uint8_t c = buf[pos];
        if (c == '"') {
            if (rawEnd != NULL) *rawEnd = pos;
            if (out != NULL && outCap > 0) out[w] = '\0';
            if (outLen != NULL) *outLen = w;
            return pos + 1;
        }
        if (c == '\\') {
            pos++;
            if (pos >= len) return len + 1;
            uint8_t esc = buf[pos++];
            uint8_t decoded = esc;
            switch (esc) {
                case '"':  decoded = '"';  break;
                case '\\': decoded = '\\'; break;
                case '/':  decoded = '/';  break;
                case 'b':  decoded = '\b'; break;
                case 'f':  decoded = '\f'; break;
                case 'n':  decoded = '\n'; break;
                case 'r':  decoded = '\r'; break;
                case 't':  decoded = '\t'; break;
                case 'u': {
                    if (pos + 4 > len) return len + 1;
                    int h0 = hexVal(buf[pos]), h1 = hexVal(buf[pos+1]),
                        h2 = hexVal(buf[pos+2]), h3 = hexVal(buf[pos+3]);
                    if (h0 < 0 || h1 < 0 || h2 < 0 || h3 < 0) return len + 1;
                    unsigned int cp = (unsigned int)((h0 << 12) | (h1 << 8) | (h2 << 4) | h3);
                    pos += 4;
                    if (out != NULL && outCap > 0) {
                        if (cp < 0x80) {
                            if (w + 1 < outCap) out[w++] = (char)cp;
                        } else if (cp < 0x800) {
                            if (w + 2 < outCap) {
                                out[w++] = (char)(0xC0 | (cp >> 6));
                                out[w++] = (char)(0x80 | (cp & 0x3F));
                            }
                        } else {
                            if (w + 3 < outCap) {
                                out[w++] = (char)(0xE0 | (cp >> 12));
                                out[w++] = (char)(0x80 | ((cp >> 6) & 0x3F));
                                out[w++] = (char)(0x80 | (cp & 0x3F));
                            }
                        }
                    }
                    continue;
                }
                default:
                    decoded = esc;
                    break;
            }
            if (out != NULL && w + 1 < outCap) {
                out[w++] = (char)decoded;
            }
            continue;
        }
        if (out != NULL && w + 1 < outCap) {
            out[w++] = (char)c;
        }
        pos++;
    }
    return len + 1;
}

static size_t skipJSONValue(const uint8_t *buf, size_t len, size_t pos) {
    pos = skipWS(buf, len, pos);
    if (pos >= len) return len + 1;
    uint8_t c = buf[pos];
    if (c == '"') {
        return scanJSONString(buf, len, pos, NULL, 0, NULL, NULL, NULL);
    }
    if (c == '{' || c == '[') {
        size_t depth = 1;
        pos++;
        while (pos < len && depth > 0) {
            uint8_t ch = buf[pos];
            if (ch == '"') {
                pos = scanJSONString(buf, len, pos, NULL, 0, NULL, NULL, NULL);
                if (pos > len) return len + 1;
                continue;
            }
            if (ch == '{' || ch == '[') {
                depth++;
            } else if (ch == '}' || ch == ']') {
                depth--;
            }
            pos++;
        }
        return depth == 0 ? pos : len + 1;
    }
    while (pos < len) {
        uint8_t ch = buf[pos];
        if (ch == ',' || ch == '}' || ch == ']' || ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n') {
            break;
        }
        pos++;
    }
    return pos;
}

typedef struct {
    char to_format[64];
    char req_model[256];
    char meta_tier[64];
    char selected_auth_id[256];
    bool has_body;
    size_t body_raw_start;
    size_t body_raw_end;
} pp_intercept_outer;

static void parseMetadataObject(const uint8_t *buf, size_t len, size_t pos, pp_intercept_outer *out) {
    pos = skipWS(buf, len, pos);
    if (pos >= len || buf[pos] != '{') return;
    pos++;
    while (pos < len) {
        pos = skipWS(buf, len, pos);
        if (pos >= len || buf[pos] == '}') return;
        char key[64];
        size_t keyLen = 0;
        pos = scanJSONString(buf, len, pos, key, sizeof(key), &keyLen, NULL, NULL);
        if (pos > len) return;
        pos = skipWS(buf, len, pos);
        if (pos >= len || buf[pos] != ':') return;
        pos = skipWS(buf, len, pos + 1);
        if (pos >= len) return;
        if (buf[pos] == '"' && strcmp(key, "service_tier") == 0) {
            pos = scanJSONString(buf, len, pos, out->meta_tier, sizeof(out->meta_tier), NULL, NULL, NULL);
        } else if (buf[pos] == '"' && strcmp(key, "selected_auth_id") == 0) {
            pos = scanJSONString(buf, len, pos, out->selected_auth_id, sizeof(out->selected_auth_id), NULL, NULL, NULL);
        } else {
            pos = skipJSONValue(buf, len, pos);
        }
        if (pos > len) return;
        pos = skipWS(buf, len, pos);
        if (pos < len && buf[pos] == ',') pos++;
    }
}

static void parseInterceptOuter(const uint8_t *buf, size_t len, pp_intercept_outer *out) {
    memset(out, 0, sizeof(*out));
    if (buf == NULL || len == 0) return;
    size_t pos = skipWS(buf, len, 0);
    if (pos >= len || buf[pos] != '{') return;
    pos++;
    while (pos < len) {
        pos = skipWS(buf, len, pos);
        if (pos >= len || buf[pos] == '}') return;
        char key[64];
        size_t keyLen = 0;
        pos = scanJSONString(buf, len, pos, key, sizeof(key), &keyLen, NULL, NULL);
        if (pos > len) return;
        pos = skipWS(buf, len, pos);
        if (pos >= len || buf[pos] != ':') return;
        pos = skipWS(buf, len, pos + 1);
        if (pos >= len) return;

        if ((strcmp(key, "ToFormat") == 0 || strcmp(key, "to_format") == 0) && buf[pos] == '"') {
            pos = scanJSONString(buf, len, pos, out->to_format, sizeof(out->to_format), NULL, NULL, NULL);
        } else if ((strcmp(key, "Model") == 0 || strcmp(key, "model") == 0) && buf[pos] == '"') {
            pos = scanJSONString(buf, len, pos, out->req_model, sizeof(out->req_model), NULL, NULL, NULL);
        } else if ((strcmp(key, "Metadata") == 0 || strcmp(key, "metadata") == 0) && buf[pos] == '{') {
            size_t objStart = pos;
            pos = skipJSONValue(buf, len, pos);
            if (pos <= len) {
                parseMetadataObject(buf, pos, objStart, out);
            }
        } else if ((strcmp(key, "Body") == 0 || strcmp(key, "body") == 0) && buf[pos] == '"') {
            size_t rs = 0, re = 0;
            pos = scanJSONString(buf, len, pos, NULL, 0, NULL, &rs, &re);
            if (pos <= len && re > rs) {
                out->has_body = true;
                out->body_raw_start = rs;
                out->body_raw_end = re;
            }
        } else {
            pos = skipJSONValue(buf, len, pos);
        }
        if (pos > len) return;
        pos = skipWS(buf, len, pos);
        if (pos < len && buf[pos] == ',') pos++;
    }
}

// Streaming Base64 decoder feeding a zero-allocation stateful top-level JSON
// scanner. Scans 40 MB JSON payloads with O(1) stack memory (~4 KiB).

static const int8_t kB64Table[256] = {
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,62,-1,-1,-1,63,
    52,53,54,55,56,57,58,59,60,61,-1,-1,-1,-2,-1,-1,
    -1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9,10,11,12,13,14,
    15,16,17,18,19,20,21,22,23,24,25,-1,-1,-1,-1,-1,
    -1,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,
    41,42,43,44,45,46,47,48,49,50,51,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
    -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
};

typedef enum {
    JST_INIT = 0,
    JST_EXPECT_KEY_OR_END,
    JST_IN_KEY,
    JST_IN_KEY_ESC,
    JST_EXPECT_COLON,
    JST_EXPECT_VALUE,
    JST_IN_VAL_STR,
    JST_IN_VAL_STR_ESC,
    JST_IN_VAL_STR_U,
    JST_IN_VAL_PRIM,
    JST_IN_NESTED,
    JST_IN_NESTED_STR,
    JST_IN_NESTED_STR_ESC,
    JST_EXPECT_COMMA_OR_END,
    JST_DONE,
    JST_ERROR
} pp_json_state;

typedef struct {
    pp_json_state state;
    size_t offset;
    size_t depth;
    size_t key_count;
    bool is_object;
    bool valid;
    bool duplicate_tier;

    // Current top-level key capture
    char cur_key[32];
    size_t cur_key_len;
    bool cur_key_overflow;
    int cur_field; // 0 = other, 1 = service_tier, 2 = model

    // Current member/value spans for exact splicing on downgrade
    size_t member_start;
    size_t val_start;
    size_t prev_comma_pos;
    bool has_prev_comma;

    // Captured target values
    char tier_val[64];
    size_t tier_len;
    bool has_tier;
    bool tier_is_string;
    size_t tier_member_start;
    size_t tier_member_end;
    size_t tier_val_start;
    size_t tier_val_end;
    size_t tier_prev_comma;
    bool tier_has_prev_comma;
    size_t tier_next_comma;
    bool tier_has_next_comma;
    bool awaiting_tier_comma;

    char model_val[256];
    size_t model_len;
    bool has_model;

    // \uXXXX escape accumulator for captured string values
    unsigned int u_val;
    int u_rem;
} pp_top_scanner;

static void topScannerInit(pp_top_scanner *sc) {
    memset(sc, 0, sizeof(*sc));
    sc->state = JST_INIT;
}

static void topScannerAppendValChar(pp_top_scanner *sc, char ch) {
    if (sc->cur_field == 1) {
        if (sc->tier_len + 1 < sizeof(sc->tier_val)) {
            sc->tier_val[sc->tier_len++] = ch;
            sc->tier_val[sc->tier_len] = '\0';
        }
    } else if (sc->cur_field == 2) {
        if (sc->model_len + 1 < sizeof(sc->model_val)) {
            sc->model_val[sc->model_len++] = ch;
            sc->model_val[sc->model_len] = '\0';
        }
    }
}

static void topScannerFinishValue(pp_top_scanner *sc, size_t endOffset, bool isString) {
    if (sc->cur_field == 1) {
        if (sc->has_tier) {
            sc->duplicate_tier = true;
        }
        sc->has_tier = true;
        sc->tier_is_string = isString;
        sc->tier_member_start = sc->member_start;
        sc->tier_member_end = endOffset;
        sc->tier_val_start = sc->val_start;
        sc->tier_val_end = endOffset;
        sc->tier_has_prev_comma = sc->has_prev_comma;
        sc->tier_prev_comma = sc->prev_comma_pos;
        sc->tier_has_next_comma = false;
        sc->awaiting_tier_comma = true;
    } else if (sc->cur_field == 2 && isString) {
        sc->has_model = true;
    }
    sc->cur_field = 0;
}

static void topScannerFeed(pp_top_scanner *sc, const uint8_t *data, size_t n) {
    for (size_t i = 0; i < n; i++) {
        uint8_t c = data[i];
        size_t pos = sc->offset++;

        // Hot fast-path: skip nested object/array bytes in tight loop.
        if (sc->state == JST_IN_NESTED) {
            if (c == '"') {
                sc->state = JST_IN_NESTED_STR;
            } else if (c == '{' || c == '[') {
                sc->depth++;
            } else if (c == '}' || c == ']') {
                sc->depth--;
                if (sc->depth == 0) {
                    topScannerFinishValue(sc, pos + 1, false);
                    sc->state = JST_EXPECT_COMMA_OR_END;
                }
            }
            continue;
        }
        if (sc->state == JST_IN_NESTED_STR) {
            if (c == '"') {
                sc->state = JST_IN_NESTED;
            } else if (c == '\\') {
                sc->state = JST_IN_NESTED_STR_ESC;
            }
            continue;
        }
        if (sc->state == JST_IN_NESTED_STR_ESC) {
            sc->state = JST_IN_NESTED_STR;
            continue;
        }

        switch (sc->state) {
            case JST_INIT:
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') break;
                if (c == '{') {
                    sc->is_object = true;
                    sc->state = JST_EXPECT_KEY_OR_END;
                } else {
                    sc->is_object = false;
                    sc->state = JST_ERROR;
                }
                break;

            case JST_EXPECT_KEY_OR_END:
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') break;
                if (c == '}') {
                    sc->valid = true;
                    sc->state = JST_DONE;
                } else if (c == '"') {
                    sc->member_start = pos;
                    sc->cur_key_len = 0;
                    sc->cur_key_overflow = false;
                    sc->cur_key[0] = '\0';
                    sc->key_count++;
                    sc->state = JST_IN_KEY;
                } else {
                    sc->state = JST_ERROR;
                }
                break;

            case JST_IN_KEY:
                if (c == '"') {
                    sc->cur_key[sc->cur_key_len] = '\0';
                    if (!sc->cur_key_overflow && strcmp(sc->cur_key, "service_tier") == 0) {
                        sc->cur_field = 1;
                        sc->tier_len = 0;
                        sc->tier_val[0] = '\0';
                    } else if (!sc->cur_key_overflow && strcmp(sc->cur_key, "model") == 0) {
                        sc->cur_field = 2;
                        sc->model_len = 0;
                        sc->model_val[0] = '\0';
                    } else {
                        sc->cur_field = 0;
                    }
                    sc->state = JST_EXPECT_COLON;
                } else if (c == '\\') {
                    sc->state = JST_IN_KEY_ESC;
                } else if (sc->cur_key_len + 1 < sizeof(sc->cur_key)) {
                    sc->cur_key[sc->cur_key_len++] = (char)c;
                } else {
                    sc->cur_key_overflow = true;
                }
                break;

            case JST_IN_KEY_ESC:
                if (sc->cur_key_len + 1 < sizeof(sc->cur_key)) {
                    sc->cur_key[sc->cur_key_len++] = (char)c;
                } else {
                    sc->cur_key_overflow = true;
                }
                sc->state = JST_IN_KEY;
                break;

            case JST_EXPECT_COLON:
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') break;
                if (c == ':') {
                    sc->state = JST_EXPECT_VALUE;
                } else {
                    sc->state = JST_ERROR;
                }
                break;

            case JST_EXPECT_VALUE:
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') break;
                sc->val_start = pos;
                if (c == '"') {
                    sc->state = JST_IN_VAL_STR;
                } else if (c == '{' || c == '[') {
                    sc->depth = 1;
                    sc->state = JST_IN_NESTED;
                } else if (c == '}' || c == ']' || c == ',') {
                    sc->state = JST_ERROR;
                } else {
                    sc->state = JST_IN_VAL_PRIM;
                }
                break;

            case JST_IN_VAL_STR:
                if (c == '"') {
                    topScannerFinishValue(sc, pos + 1, true);
                    sc->state = JST_EXPECT_COMMA_OR_END;
                } else if (c == '\\') {
                    sc->state = JST_IN_VAL_STR_ESC;
                } else if (sc->cur_field != 0) {
                    topScannerAppendValChar(sc, (char)c);
                }
                break;

            case JST_IN_VAL_STR_ESC:
                if (c == 'u') {
                    sc->u_val = 0;
                    sc->u_rem = 4;
                    sc->state = JST_IN_VAL_STR_U;
                } else {
                    char dec = (char)c;
                    switch (c) {
                        case 'b': dec = '\b'; break;
                        case 'f': dec = '\f'; break;
                        case 'n': dec = '\n'; break;
                        case 'r': dec = '\r'; break;
                        case 't': dec = '\t'; break;
                        default: break;
                    }
                    if (sc->cur_field != 0) topScannerAppendValChar(sc, dec);
                    sc->state = JST_IN_VAL_STR;
                }
                break;

            case JST_IN_VAL_STR_U: {
                int hv = hexVal(c);
                if (hv < 0) {
                    sc->state = JST_ERROR;
                    break;
                }
                sc->u_val = (sc->u_val << 4) | (unsigned int)hv;
                sc->u_rem--;
                if (sc->u_rem == 0) {
                    if (sc->cur_field != 0 && sc->u_val < 0x80) {
                        topScannerAppendValChar(sc, (char)sc->u_val);
                    }
                    sc->state = JST_IN_VAL_STR;
                }
                break;
            }

            case JST_IN_VAL_PRIM:
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                    topScannerFinishValue(sc, pos, false);
                    sc->state = JST_EXPECT_COMMA_OR_END;
                } else if (c == ',') {
                    topScannerFinishValue(sc, pos, false);
                    if (sc->awaiting_tier_comma) {
                        sc->tier_has_next_comma = true;
                        sc->tier_next_comma = pos;
                        sc->awaiting_tier_comma = false;
                    }
                    sc->has_prev_comma = true;
                    sc->prev_comma_pos = pos;
                    sc->state = JST_EXPECT_KEY_OR_END;
                } else if (c == '}') {
                    topScannerFinishValue(sc, pos, false);
                    sc->awaiting_tier_comma = false;
                    sc->valid = true;
                    sc->state = JST_DONE;
                }
                break;

            case JST_EXPECT_COMMA_OR_END:
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') break;
                if (c == ',') {
                    if (sc->awaiting_tier_comma) {
                        sc->tier_has_next_comma = true;
                        sc->tier_next_comma = pos;
                        sc->awaiting_tier_comma = false;
                    }
                    sc->has_prev_comma = true;
                    sc->prev_comma_pos = pos;
                    sc->state = JST_EXPECT_KEY_OR_END;
                } else if (c == '}') {
                    sc->awaiting_tier_comma = false;
                    sc->valid = true;
                    sc->state = JST_DONE;
                } else {
                    sc->state = JST_ERROR;
                }
                break;

            case JST_DONE:
                if (c != ' ' && c != '\t' && c != '\r' && c != '\n') {
                    sc->valid = false;
                    sc->state = JST_ERROR;
                }
                break;

            default:
                break;
        }
    }
}

// Streams base64 bytes from buf[start..end) into scanner in 4 KiB stack chunks.
// Returns total decoded byte count.
static size_t streamBase64ToScanner(const uint8_t *buf, size_t start, size_t end, pp_top_scanner *sc) {
    uint8_t chunk[4096];
    size_t chunkLen = 0;
    size_t totalDecoded = 0;
    uint32_t acc = 0;
    int bits = 0;

    for (size_t i = start; i < end; i++) {
        uint8_t c = buf[i];
        if (c == '\\' && i + 1 < end && buf[i + 1] == '/') {
            c = '/';
            i++;
        }
        int8_t v = kB64Table[c];
        if (v < 0) {
            if (v == -2) break; // '=' padding
            continue;           // ignore whitespace
        }
        acc = (acc << 6) | (uint32_t)v;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            chunk[chunkLen++] = (uint8_t)((acc >> bits) & 0xFF);
            totalDecoded++;
            if (chunkLen == sizeof(chunk)) {
                topScannerFeed(sc, chunk, chunkLen);
                chunkLen = 0;
                if (sc->state == JST_ERROR) {
                    return totalDecoded;
                }
            }
        }
    }
    if (chunkLen > 0 && sc->state != JST_ERROR) {
        topScannerFeed(sc, chunk, chunkLen);
    }
    return totalDecoded;
}

static uint8_t *decodeBase64ToMalloc(const uint8_t *buf, size_t start, size_t end, size_t *outLen) {
    size_t maxOut = ((end - start) / 4) * 3 + 4;
    uint8_t *out = malloc(maxOut);
    if (out == NULL) return NULL;
    size_t w = 0;
    uint32_t acc = 0;
    int bits = 0;
    for (size_t i = start; i < end; i++) {
        uint8_t c = buf[i];
        if (c == '\\' && i + 1 < end && buf[i + 1] == '/') {
            c = '/';
            i++;
        }
        int8_t v = kB64Table[c];
        if (v < 0) {
            if (v == -2) break;
            continue;
        }
        acc = (acc << 6) | (uint32_t)v;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out[w++] = (uint8_t)((acc >> bits) & 0xFF);
        }
    }
    *outLen = w;
    return out;
}

static size_t encodeBase64(const uint8_t *src, size_t srcLen, char *dst) {
    static const char kEnc[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t i = 0, o = 0;
    while (i + 3 <= srcLen) {
        uint32_t v = ((uint32_t)src[i] << 16) | ((uint32_t)src[i + 1] << 8) | (uint32_t)src[i + 2];
        dst[o++] = kEnc[(v >> 18) & 0x3F];
        dst[o++] = kEnc[(v >> 12) & 0x3F];
        dst[o++] = kEnc[(v >> 6) & 0x3F];
        dst[o++] = kEnc[v & 0x3F];
        i += 3;
    }
    if (i < srcLen) {
        uint32_t v = (uint32_t)src[i] << 16;
        if (i + 1 < srcLen) v |= (uint32_t)src[i + 1] << 8;
        dst[o++] = kEnc[(v >> 18) & 0x3F];
        dst[o++] = kEnc[(v >> 12) & 0x3F];
        dst[o++] = (i + 1 < srcLen) ? kEnc[(v >> 6) & 0x3F] : '=';
        dst[o++] = '=';
    }
    dst[o] = '\0';
    return o;
}

static int setResponseLiteral(cliproxy_buffer *response, const char *lit) {
    size_t n = strlen(lit);
    void *ptr = malloc(n);
    if (ptr == NULL) return 1;
    memcpy(ptr, lit, n);
    response->ptr = ptr;
    response->len = n;
    return 0;
}

static int setResponseBodyBase64(cliproxy_buffer *response, const uint8_t *bodyBytes, size_t bodyLen) {
    static const char kPrefix[] = "{\"ok\":true,\"result\":{\"Body\":\"";
    static const char kSuffix[] = "\"}}";
    size_t b64Cap = ((bodyLen + 2) / 3) * 4;
    size_t total = (sizeof(kPrefix) - 1) + b64Cap + (sizeof(kSuffix) - 1);
    char *out = malloc(total + 1);
    if (out == NULL) return 1;
    memcpy(out, kPrefix, sizeof(kPrefix) - 1);
    size_t encLen = encodeBase64(bodyBytes, bodyLen, out + (sizeof(kPrefix) - 1));
    memcpy(out + (sizeof(kPrefix) - 1) + encLen, kSuffix, sizeof(kSuffix) - 1);
    response->ptr = out;
    response->len = (sizeof(kPrefix) - 1) + encLen + (sizeof(kSuffix) - 1);
    return 0;
}

// Rewrites an Ultrafast body in pure C by splicing ONLY the service_tier byte
// range (ZERO Foundation AST, ZERO NSMutableDictionary). Returns 0 on success,
// -1 if the body cannot be safely rewritten (caller falls back to 409).
static int downgradePureC(const uint8_t *rpcBytes, const pp_intercept_outer *outer,
                          const pp_top_scanner *sc, const pp_policy *pol,
                          const char *selected, cliproxy_buffer *response) {
    bool allowFast = (!pol->has_fast_ids) || listContainsCStr(pol->fast_ids, pol->fast_count, selected);

    if (!outer->has_body) {
        const char *lit = allowFast ? "{\"service_tier\":\"priority\"}" : "{}";
        return setResponseBodyBase64(response, (const uint8_t *)lit, strlen(lit));
    }
    if (!sc->is_object || !sc->valid) {
        return -1;
    }

    size_t decodedLen = 0;
    uint8_t *decoded = decodeBase64ToMalloc(rpcBytes, outer->body_raw_start, outer->body_raw_end, &decodedLen);
    if (decoded == NULL) {
        return -1;
    }

    // Rare case: duplicate service_tier keys in the same JSON object — fall back
    // to Foundation mutable rewrite inside an autoreleasepool.
    if (sc->duplicate_tier) {
        int rc = -1;
        @autoreleasepool {
            NSData *raw = [NSData dataWithBytesNoCopy:decoded length:decodedLen freeWhenDone:NO];
            id parsed = [NSJSONSerialization JSONObjectWithData:raw options:NSJSONReadingMutableContainers error:nil];
            if ([parsed isKindOfClass:[NSMutableDictionary class]]) {
                NSMutableDictionary *mut = parsed;
                if (allowFast) {
                    mut[@"service_tier"] = @"priority";
                } else {
                    [mut removeObjectForKey:@"service_tier"];
                }
                NSData *rewritten = [NSJSONSerialization dataWithJSONObject:mut options:NSJSONWritingWithoutEscapingSlashes error:nil];
                if (rewritten != nil) {
                    rc = setResponseBodyBase64(response, rewritten.bytes, rewritten.length);
                }
            }
        }
        free(decoded);
        return rc;
    }

    uint8_t *patched = NULL;
    size_t patchedLen = 0;
    if (allowFast) {
        static const char kPriorityVal[] = "\"priority\"";
        if (sc->has_tier) {
            size_t before = sc->tier_val_start;
            size_t afterStart = sc->tier_val_end;
            size_t afterLen = decodedLen - afterStart;
            patchedLen = before + (sizeof(kPriorityVal) - 1) + afterLen;
            patched = malloc(patchedLen);
            if (patched != NULL) {
                memcpy(patched, decoded, before);
                memcpy(patched + before, kPriorityVal, sizeof(kPriorityVal) - 1);
                memcpy(patched + before + (sizeof(kPriorityVal) - 1), decoded + afterStart, afterLen);
            }
        } else {
            // Insert "service_tier":"priority" before final '}'
            size_t closePos = decodedLen;
            while (closePos > 0 && decoded[closePos - 1] != '}') closePos--;
            if (closePos == 0) {
                free(decoded);
                return -1;
            }
            closePos--;
            const char *ins = sc->key_count > 0 ? ",\"service_tier\":\"priority\"" : "\"service_tier\":\"priority\"";
            size_t insLen = strlen(ins);
            patchedLen = decodedLen + insLen;
            patched = malloc(patchedLen);
            if (patched != NULL) {
                memcpy(patched, decoded, closePos);
                memcpy(patched + closePos, ins, insLen);
                memcpy(patched + closePos + insLen, decoded + closePos, decodedLen - closePos);
            }
        }
    } else {
        // Remove service_tier member cleanly (Standard fallback).
        if (!sc->has_tier) {
            int rc = setResponseBodyBase64(response, decoded, decodedLen);
            free(decoded);
            return rc;
        }
        size_t cutStart = sc->tier_member_start;
        size_t cutEnd = sc->tier_member_end;
        if (sc->tier_has_next_comma) {
            cutEnd = sc->tier_next_comma + 1;
        } else if (sc->tier_has_prev_comma) {
            cutStart = sc->tier_prev_comma;
        }
        size_t afterLen = decodedLen - cutEnd;
        patchedLen = cutStart + afterLen;
        patched = malloc(patchedLen > 0 ? patchedLen : 1);
        if (patched != NULL) {
            if (cutStart > 0) memcpy(patched, decoded, cutStart);
            if (afterLen > 0) memcpy(patched + cutStart, decoded + cutEnd, afterLen);
        }
    }
    free(decoded);
    if (patched == NULL) {
        return -1;
    }
    int rc = setResponseBodyBase64(response, patched, patchedLen);
    free(patched);
    return rc;
}

static int guardPureC(const uint8_t *bytes, size_t length, cliproxy_buffer *response) {
    pp_intercept_outer outer;
    parseInterceptOuter(bytes, length, &outer);

    pp_top_scanner sc;
    topScannerInit(&sc);
    if (outer.has_body) {
        streamBase64ToScanner(bytes, outer.body_raw_start, outer.body_raw_end, &sc);
    }

    char tier[64] = {0};
    if (sc.has_tier && sc.tier_is_string) {
        normalizeTierCStr(sc.tier_val, sc.tier_len, tier, sizeof(tier));
    }
    if (tier[0] == '\0' && (!outer.has_body || !sc.is_object || !sc.valid || sc.key_count == 0)) {
        normalizeTierCStr(outer.meta_tier, strlen(outer.meta_tier), tier, sizeof(tier));
    }
    if (!isPremiumTierCStr(tier)) {
        return setResponseLiteral(response, "{\"ok\":true,\"result\":{}}");
    }

    char model[256] = {0};
    if (sc.has_model) {
        normalizeBaseModelCStr(sc.model_val, sc.model_len, model, sizeof(model));
    }
    if (model[0] == '\0') {
        normalizeBaseModelCStr(outer.req_model, strlen(outer.req_model), model, sizeof(model));
    }

    char format[64] = {0};
    {
        const char *s = outer.to_format;
        size_t sl = strlen(s);
        while (sl > 0 && isspace((unsigned char)s[0])) { s++; sl--; }
        while (sl > 0 && isspace((unsigned char)s[sl - 1])) { sl--; }
        size_t o = 0;
        for (size_t i = 0; i < sl && o + 1 < sizeof(format); i++) {
            format[o++] = (char)tolower((unsigned char)s[i]);
        }
        format[o] = '\0';
    }

    char selected[256] = {0};
    {
        const char *s = outer.selected_auth_id;
        size_t sl = strlen(s);
        while (sl > 0 && isspace((unsigned char)s[0])) { s++; sl--; }
        while (sl > 0 && isspace((unsigned char)s[sl - 1])) { sl--; }
        if (sl >= sizeof(selected)) sl = sizeof(selected) - 1;
        memcpy(selected, s, sl);
        selected[sl] = '\0';
    }

    pp_policy *pol = acquirePolicy();
    bool isManaged = false;
    bool allowed = policyTierCheck(pol, tier, model, selected, &isManaged);
    if (!isManaged) {
        policyRelease(pol);
        return setResponseLiteral(response, "{\"ok\":true,\"result\":{}}");
    }
    if (strcmp(format, "codex") == 0 && allowed) {
        policyRelease(pol);
        return setResponseLiteral(response, "{\"ok\":true,\"result\":{}}");
    }
    if (strcmp(format, "codex") == 0 && strcmp(tier, "ultrafast") == 0 && policyAllowsUltrafastFallback(pol)) {
        int rc = downgradePureC(bytes, &outer, &sc, pol, selected, response);
        policyRelease(pol);
        if (rc == 0) {
            return 0;
        }
        // Fall through to 409 terminate if body couldn't be rewritten safely.
    } else {
        policyRelease(pol);
    }

    static const char kRejectBody[] =
        "{\"error\":{\"message\":\"This request is pinned to a credential that cannot serve the requested Codex speed. Start a new chat or reconnect with full context.\",\"type\":\"invalid_request_error\",\"code\":\"poolpilot_tier_unavailable\"}}";
    char b64Err[((sizeof(kRejectBody) - 1 + 2) / 3) * 4 + 1];
    encodeBase64((const uint8_t *)kRejectBody, sizeof(kRejectBody) - 1, b64Err);

    static const char kFmtPrefix[] =
        "{\"ok\":true,\"result\":{\"Terminate\":true,\"StatusCode\":409,\"ResponseHeaders\":{\"Content-Type\":[\"application/json\"]},\"ResponseBody\":\"";
    static const char kFmtSuffix[] = "\"}}";
    size_t b64Len = strlen(b64Err);
    size_t total = (sizeof(kFmtPrefix) - 1) + b64Len + (sizeof(kFmtSuffix) - 1);
    char *out = malloc(total);
    if (out == NULL) return 1;
    memcpy(out, kFmtPrefix, sizeof(kFmtPrefix) - 1);
    memcpy(out + (sizeof(kFmtPrefix) - 1), b64Err, b64Len);
    memcpy(out + (sizeof(kFmtPrefix) - 1) + b64Len, kFmtSuffix, sizeof(kFmtSuffix) - 1);
    response->ptr = out;
    response->len = total;
    return 0;
}

// ---------------------------------------------------------------------------
// scheduler.pick & plugin.register (tiny metadata payloads, no request body).
// ---------------------------------------------------------------------------

static NSString *const unavailableCode = @"poolpilot_tier_unavailable";
static NSString *const unavailableMessage = @"No eligible credential can serve the requested Codex speed. If you changed speed in a WebSocket chat, start a new chat or reconnect with full context.";

static NSString *bestCandidateFromList(char *const *ids, size_t idCount, const pp_policy *pol,
                                       const char *model, bool checkModel, NSDictionary *request) {
    NSString *winner = nil;
    NSInteger bestPriority = NSIntegerMin;
    size_t bestIndex = SIZE_MAX;

    for (id value in array(request[@"Candidates"] ?: request[@"candidates"])) {
        NSDictionary *candidate = dictionary(value);
        NSString *candidateID = string(candidate[@"ID"] ?: candidate[@"id"]);
        NSString *provider = string(candidate[@"Provider"] ?: candidate[@"provider"]).lowercaseString;
        NSString *status = string(candidate[@"Status"] ?: candidate[@"status"]).lowercaseString;
        if (![provider isEqualToString:@"codex"] || [status isEqualToString:@"disabled"] || candidateID.length == 0) {
            continue;
        }
        const char *cid = candidateID.UTF8String;
        size_t idx = SIZE_MAX;
        for (size_t i = 0; i < idCount; i++) {
            if (strcmp(ids[i], cid) == 0) {
                idx = i;
                break;
            }
        }
        if (idx == SIZE_MAX) {
            continue;
        }
        if (checkModel && !policyServesUltrafast(pol, cid, model)) {
            continue;
        }
        id rawPriority = candidate[@"Priority"] ?: candidate[@"priority"];
        NSInteger priority = [rawPriority isKindOfClass:[NSNumber class]] ? [rawPriority integerValue] : 0;
        if (winner == nil || priority > bestPriority || (priority == bestPriority && idx < bestIndex)) {
            winner = candidateID;
            bestPriority = priority;
            bestIndex = idx;
        }
    }
    return winner;
}

static NSDictionary *pick(NSDictionary *request) {
    NSDictionary *options = dictionary(request[@"Options"] ?: request[@"options"]);
    NSDictionary *metadata = dictionary(options[@"Metadata"] ?: options[@"metadata"]);
    NSString *rawTier = string(metadata[@"service_tier"]);
    char tier[64];
    normalizeTierCStr(rawTier.UTF8String, strlen(rawTier.UTF8String), tier, sizeof(tier));
    if (!isPremiumTierCStr(tier)) {
        return @{@"handled": @NO};
    }

    NSString *rawModel = string(request[@"Model"] ?: request[@"model"]);
    char model[256];
    normalizeBaseModelCStr(rawModel.UTF8String, strlen(rawModel.UTF8String), model, sizeof(model));

    pp_policy *pol = acquirePolicy();
    NSDictionary *result = nil;

    if (strcmp(tier, "ultrafast") == 0) {
        NSString *winner = bestCandidateFromList(pol->ultrafast_ids, pol->ultrafast_count, pol, model, true, request);
        if (winner != nil) {
            result = @{@"handled": @YES, @"auth_id": winner};
        } else if (policyAllowsUltrafastFallback(pol)) {
            if (!pol->has_fast_ids) {
                result = @{@"handled": @NO};
            } else {
                NSString *fast = bestCandidateFromList(pol->fast_ids, pol->fast_count, pol, "", false, request);
                if (fast != nil) {
                    result = @{@"handled": @YES, @"auth_id": fast};
                }
            }
        }
    } else if (strcmp(tier, "priority") == 0) {
        if (!pol->has_fast_ids) {
            result = @{@"handled": @NO};
        } else {
            NSString *winner = bestCandidateFromList(pol->fast_ids, pol->fast_count, pol, "", false, request);
            if (winner != nil) {
                result = @{@"handled": @YES, @"auth_id": winner};
            }
        }
    }

    policyRelease(pol);
    return result;
}

static NSDictionary *registration(void) {
    return @{
        @"schema_version": @10,
        @"metadata": @{
            @"name": @"poolpilot-tier",
            @"version": @"0.3.1",
            @"Author": @"PoolPilot",
            @"GitHubRepository": @"https://github.com/router-for-me/CLIProxyAPI",
            @"ConfigFields": @[@{
                @"name": @"policy_path",
                @"type": @"string",
                @"description": @"Absolute path to PoolPilot's private JSON tier policy"
            }]
        },
        @"capabilities": @{
            @"scheduler": @YES,
            @"scheduler_across_priorities": @YES,
            @"request_interceptor": @YES,
            @"request_interceptor_omit_body_before": @YES
        }
    };
}

static int call(char *method, uint8_t *bytes, size_t length, cliproxy_buffer *response) {
    if (response == NULL) {
        return 1;
    }
    *response = (cliproxy_buffer){0};
    if (method == NULL) {
        return 1;
    }

    // Pure-C zero-copy hot path for request.intercept_after: zero NSData copy,
    // zero NSJSONSerialization AST, zero Foundation objects.
    if (strcmp(method, "request.intercept_after") == 0) {
        return guardPureC(bytes, length, response);
    }
    if (strcmp(method, "request.patch_body_after") == 0 ||
        strcmp(method, "request.patch_body_before") == 0 ||
        strcmp(method, "request.intercept_before") == 0) {
        return setResponseLiteral(response, "{\"ok\":true,\"result\":{}}");
    }

    @autoreleasepool {
        NSData *inputData = (bytes == NULL || length == 0)
            ? nil
            : [NSData dataWithBytesNoCopy:bytes length:length freeWhenDone:NO];
        NSDictionary *request = inputData == nil ? @{} : jsonDictionary(inputData);
        NSDictionary *result;
        if (strcmp(method, "plugin.register") == 0 || strcmp(method, "plugin.reconfigure") == 0) {
            NSString *path = pathFromConfig(request);
            if (path == nil) {
                NSString *environmentPath = NSProcessInfo.processInfo.environment[@"POOLPILOT_TIER_POLICY"];
                path = [environmentPath isAbsolutePath] ? environmentPath : nil;
            }
            setPolicyPath(path ? path.UTF8String : NULL);
            result = registration();
        } else if (strcmp(method, "scheduler.pick") == 0) {
            result = pick(request);
        } else {
            result = @{};
        }
        NSDictionary *envelope = result != nil
            ? @{@"ok": @YES, @"result": result}
            : @{@"ok": @NO, @"error": @{
                    @"code": unavailableCode, @"message": unavailableMessage, @"http_status": @409
                }};
        NSData *wire = [NSJSONSerialization dataWithJSONObject:envelope options:0 error:nil];
        if (wire == nil) {
            return 1;
        }
        response->ptr = malloc(wire.length);
        if (response->ptr == NULL) {
            return 1;
        }
        memcpy(response->ptr, wire.bytes, wire.length);
        response->len = wire.length;
        return 0;
    }
}

static void releaseBuffer(void *ptr, size_t length) {
    (void)length;
    free(ptr);
}

static void shutdownPlugin(void) {
    setPolicyPath(NULL);
}

__attribute__((visibility("default")))
int cliproxy_plugin_init(const cliproxy_host_api *host, cliproxy_plugin_api *plugin) {
    if (host == NULL || host->abi_version != 1 || plugin == NULL) {
        return 1;
    }
    *plugin = (cliproxy_plugin_api){1, call, releaseBuffer, shutdownPlugin};
    return 0;
}
