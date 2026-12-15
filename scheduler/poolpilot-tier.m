#import <Foundation/Foundation.h>
#import <stdint.h>
#import <stdlib.h>
#import <string.h>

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

static NSLock *configLock(void) {
    static NSLock *lock;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ lock = [[NSLock alloc] init]; });
    return lock;
}

static NSString *policyPath;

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

static NSDictionary *policy(void) {
    NSLock *lock = configLock();
    [lock lock];
    NSString *path = policyPath;
    [lock unlock];
    if (path.length == 0) {
        return @{};
    }
    return jsonDictionary([NSData dataWithContentsOfFile:path options:NSDataReadingMappedIfSafe error:nil]);
}

static NSString *normalizeTier(id value) {
    NSString *tier = string(value).lowercaseString;
    return [tier isEqualToString:@"fast"] ? @"priority" : tier;
}

// "gpt-6.2-sol(high)" -> "gpt-6.2-sol": the proxy accepts a thinking suffix on the model name.
static NSString *baseModel(id value) {
    NSString *model = string(value).lowercaseString;
    NSRange suffix = [model rangeOfString:@"("];
    return suffix.location == NSNotFound ? model : [model substringToIndex:suffix.location];
}

// An account's Ultrafast entitlement can cover only some models (a Pro seat gets it for one model).
// `ultrafast_models` maps a credential ID to the models it may serve at Ultrafast; a credential it
// doesn't mention, or a request without a model, keeps the plain list's all-models behavior.
static BOOL servesUltrafast(NSString *credential, NSString *model, NSDictionary *currentPolicy) {
    id models = dictionary(currentPolicy[@"ultrafast_models"])[credential];
    if (model.length == 0 || ![models isKindOfClass:[NSArray class]]) {
        return YES;
    }
    for (id value in models) {
        if ([baseModel(value) isEqualToString:model]) {
            return YES;
        }
    }
    return NO;
}

static NSArray<NSString *> *allowedIDs(NSString *tier, NSDictionary *currentPolicy, NSString *model) {
    if ([tier isEqualToString:@"ultrafast"]) {
        // The dashboard publishes every entitlement-detected credential, preferred first.
        // The single-ID key remains for hand-written policies.
        NSMutableArray<NSString *> *ids = [NSMutableArray array];
        for (id value in array(currentPolicy[@"ultrafast_auth_ids"])) {
            NSString *id = string(value);
            if (id.length > 0 && ![ids containsObject:id] && servesUltrafast(id, model, currentPolicy)) {
                [ids addObject:id];
            }
        }
        NSString *legacy = string(currentPolicy[@"ultrafast_auth_id"]);
        if (legacy.length > 0 && ![ids containsObject:legacy] && servesUltrafast(legacy, model, currentPolicy)) {
            [ids addObject:legacy];
        }
        return ids;
    }
    if ([tier isEqualToString:@"priority"] && currentPolicy[@"fast_auth_ids"] != nil) {
        NSMutableArray<NSString *> *ids = [NSMutableArray array];
        for (id value in array(currentPolicy[@"fast_auth_ids"])) {
            NSString *id = string(value);
            if (id.length > 0) {
                [ids addObject:id];
            }
        }
        return ids;
    }
    return nil;
}

static BOOL isPremium(NSString *tier) {
    return [tier isEqualToString:@"ultrafast"] || [tier isEqualToString:@"priority"];
}

// Graceful by default: when the entitled credential can't take an Ultrafast request, serve it as Fast on
// another credential. `"ultrafast_fallback": false` restores strict rejection. A missing policy still fails closed.
static BOOL ultrafastFallback(NSDictionary *currentPolicy) {
    if (allowedIDs(@"ultrafast", currentPolicy, nil).count == 0) {
        return NO;
    }
    id value = currentPolicy[@"ultrafast_fallback"];
    return ![value isKindOfClass:[NSNumber class]] || [value boolValue];
}

static NSString *const unavailableCode = @"poolpilot_tier_unavailable";
static NSString *const unavailableMessage = @"No eligible credential can serve the requested Codex speed. If you changed speed in a WebSocket chat, start a new chat or reconnect with full context.";

static NSString *bestCandidate(NSArray<NSString *> *ids, NSDictionary *request) {
    NSString *winner = nil;
    NSInteger bestPriority = NSIntegerMin;
    for (id value in array(request[@"Candidates"] ?: request[@"candidates"])) {
        NSDictionary *candidate = dictionary(value);
        NSString *candidateID = string(candidate[@"ID"] ?: candidate[@"id"]);
        NSString *provider = string(candidate[@"Provider"] ?: candidate[@"provider"]).lowercaseString;
        NSString *status = string(candidate[@"Status"] ?: candidate[@"status"]).lowercaseString;
        if (![provider isEqualToString:@"codex"] || ![ids containsObject:candidateID] ||
            [status isEqualToString:@"disabled"]) {
            continue;
        }
        id rawPriority = candidate[@"Priority"] ?: candidate[@"priority"];
        NSInteger priority = [rawPriority isKindOfClass:[NSNumber class]] ? [rawPriority integerValue] : 0;
        if (winner == nil || priority > bestPriority ||
            (priority == bestPriority && [ids indexOfObject:candidateID] < [ids indexOfObject:winner])) {
            winner = candidateID;
            bestPriority = priority;
        }
    }
    return winner;
}

static NSDictionary *pick(NSDictionary *request) {
    NSDictionary *options = dictionary(request[@"Options"] ?: request[@"options"]);
    NSDictionary *metadata = dictionary(options[@"Metadata"] ?: options[@"metadata"]);
    NSString *tier = normalizeTier(metadata[@"service_tier"]);
    if (!isPremium(tier)) {
        return @{@"handled": @NO};
    }
    NSDictionary *currentPolicy = policy();
    NSArray<NSString *> *ids = allowedIDs(tier, currentPolicy, baseModel(request[@"Model"] ?: request[@"model"]));
    if (ids == nil) {
        return @{@"handled": @NO};
    }
    NSString *winner = bestCandidate(ids, request);
    if (winner != nil) {
        return @{@"handled": @YES, @"auth_id": winner};
    }
    if ([tier isEqualToString:@"ultrafast"] && ultrafastFallback(currentPolicy)) {
        // The after-auth guard rewrites the body to Fast for whichever credential is chosen here.
        NSArray<NSString *> *fastIDs = allowedIDs(@"priority", currentPolicy, nil);
        if (fastIDs == nil) {
            return @{@"handled": @NO};
        }
        NSString *fast = bestCandidate(fastIDs, request);
        if (fast != nil) {
            return @{@"handled": @YES, @"auth_id": fast};
        }
    }
    return nil;
}

// Rewrites an Ultrafast body for a credential that can't serve it: Fast when that credential may use Fast,
// Standard otherwise. Returns nil when the body can't be rewritten safely.
static NSDictionary *downgrade(NSDictionary *request, NSDictionary *currentPolicy, NSString *selected) {
    NSData *raw = decodeBase64(request[@"Body"] ?: request[@"body"]);
    id parsed = raw.length == 0 ? [NSMutableDictionary dictionary]
        : [NSJSONSerialization JSONObjectWithData:raw options:NSJSONReadingMutableContainers error:nil];
    if (![parsed isKindOfClass:[NSMutableDictionary class]]) {
        return nil;
    }
    NSMutableDictionary *body = parsed;
    NSArray<NSString *> *fastIDs = allowedIDs(@"priority", currentPolicy, nil);
    if (fastIDs == nil || [fastIDs containsObject:selected]) {
        body[@"service_tier"] = @"priority";
    } else {
        [body removeObjectForKey:@"service_tier"];
    }
    NSData *rewritten = [NSJSONSerialization dataWithJSONObject:body options:NSJSONWritingWithoutEscapingSlashes error:nil];
    return rewritten == nil ? nil : @{@"Body": [rewritten base64EncodedStringWithOptions:0]};
}

static NSDictionary *guard(NSDictionary *request) {
    NSDictionary *metadata = dictionary(request[@"Metadata"] ?: request[@"metadata"]);
    NSDictionary *body = jsonDictionary(decodeBase64(request[@"Body"] ?: request[@"body"]));
    NSString *tier = normalizeTier(body[@"service_tier"]);
    if (tier.length == 0 && body.count == 0) {
        tier = normalizeTier(metadata[@"service_tier"]);
    }
    if (!isPremium(tier)) {
        return @{};
    }
    NSDictionary *currentPolicy = policy();
    NSString *model = baseModel(body[@"model"]);
    if (model.length == 0) {
        model = baseModel(request[@"Model"] ?: request[@"model"]);
    }
    NSArray<NSString *> *ids = allowedIDs(tier, currentPolicy, model);
    if (ids == nil) {
        return @{};
    }
    NSString *format = string(request[@"ToFormat"] ?: request[@"to_format"]).lowercaseString;
    NSString *selected = string(metadata[@"selected_auth_id"]);
    if ([format isEqualToString:@"codex"] && [ids containsObject:selected]) {
        return @{};
    }
    if ([format isEqualToString:@"codex"] && [tier isEqualToString:@"ultrafast"] && ultrafastFallback(currentPolicy)) {
        NSDictionary *rewritten = downgrade(request, currentPolicy, selected);
        if (rewritten != nil) {
            return rewritten;
        }
    }
    NSDictionary *error = @{@"error": @{
        @"message": @"This request is pinned to a credential that cannot serve the requested Codex speed. Start a new chat or reconnect with full context.",
        @"type": @"invalid_request_error",
        @"code": unavailableCode
    }};
    NSData *payload = [NSJSONSerialization dataWithJSONObject:error options:0 error:nil];
    return @{
        @"Terminate": @YES,
        @"StatusCode": @409,
        @"ResponseHeaders": @{@"Content-Type": @[@"application/json"]},
        @"ResponseBody": [payload base64EncodedStringWithOptions:0]
    };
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
    @autoreleasepool {
        NSDictionary *request = bytes == NULL ? @{} : jsonDictionary([NSData dataWithBytes:bytes length:length]);
        NSDictionary *result;
        if (strcmp(method, "plugin.register") == 0 || strcmp(method, "plugin.reconfigure") == 0) {
            NSString *path = pathFromConfig(request);
            if (path == nil) {
                NSString *environmentPath = NSProcessInfo.processInfo.environment[@"POOLPILOT_TIER_POLICY"];
                path = [environmentPath isAbsolutePath] ? environmentPath : nil;
            }
            NSLock *lock = configLock();
            [lock lock];
            policyPath = path;
            [lock unlock];
            result = registration();
        } else if (strcmp(method, "scheduler.pick") == 0) {
            result = pick(request);
        } else if (strcmp(method, "request.intercept_after") == 0) {
            result = guard(request);
        } else {
            result = @{};
        }
        NSDictionary *envelope = result != nil
            ? @{@"ok": @YES, @"result": result}
            : @{@"ok": @NO, @"error": @{
                    @"code": unavailableCode, @"message": unavailableMessage, @"http_status": @409
                }};
        NSData *wire = [NSJSONSerialization dataWithJSONObject:envelope options:0 error:nil];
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
    NSLock *lock = configLock();
    [lock lock];
    policyPath = nil;
    [lock unlock];
}

__attribute__((visibility("default")))
int cliproxy_plugin_init(const cliproxy_host_api *host, cliproxy_plugin_api *plugin) {
    if (host == NULL || host->abi_version != 1 || plugin == NULL) {
        return 1;
    }
    *plugin = (cliproxy_plugin_api){1, call, releaseBuffer, shutdownPlugin};
    return 0;
}
