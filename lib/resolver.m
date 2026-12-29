// DHCP can supply encrypted resolvers separately from the DNS addresses
// wg-quick overrides. Only edit transient physical-service state. Keep the
// displaced value on that very dictionary so a new lease supersedes it.
#import <Foundation/Foundation.h>
#import <SystemConfiguration/SystemConfiguration.h>

static NSString *const advertised = @"EncryptedServers";
static NSString *const saved = @"WifiWireguardSavedEncryptedServers";

static NSDictionary *adjust(NSDictionary *dns, BOOL protect) {
    NSMutableDictionary *next = [dns mutableCopy];
    if (protect && dns[advertised]) {
        next[saved] = dns[advertised];
        [next removeObjectForKey:advertised];
    } else if (!protect && dns[saved]) {
        if (!dns[advertised]) next[advertised] = dns[saved];
        [next removeObjectForKey:saved];
    }
    return next;
}

#ifdef TEST_RESOLVER
int main(void) {
    @autoreleasepool {
        NSDictionary *plain = @{@"ServerAddresses": @[@"192.0.2.53"]};
        NSMutableDictionary *lease = [plain mutableCopy];
        lease[advertised] = @[@"old"];
        NSDictionary *filtered = adjust(lease, YES);
        assert(!filtered[advertised] && [filtered[saved] isEqual:lease[advertised]]);
        assert([adjust(filtered, YES) isEqual:filtered]);
        assert([adjust(filtered, NO) isEqual:lease]);
        assert([adjust(plain, YES) isEqual:plain] && [adjust(plain, NO) isEqual:plain]);
        NSMutableDictionary *renewed = [filtered mutableCopy];
        renewed[advertised] = @[@"new"];
        assert([adjust(renewed, NO)[advertised] isEqual:@[@"new"]]);
        assert([adjust(adjust(renewed, YES), NO)[advertised] isEqual:@[@"new"]]);
        puts("PASS: DNS state restoration respects a replacement lease");
    }
}
#else
static NSDictionary *readState(SCDynamicStoreRef store, NSString *key) {
    id value = CFBridgingRelease(SCDynamicStoreCopyValue(store, (__bridge CFStringRef)key));
    return [value isKindOfClass:NSDictionary.class] ? value : nil;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc != 2 || (strcmp(argv[1], "sync") && strcmp(argv[1], "restore"))) return 64;
        BOOL sync = !strcmp(argv[1], "sync");
        NSSet *servers = nil;
        if (sync) {
            NSData *data = [NSFileHandle.fileHandleWithStandardInput readDataToEndOfFile];
            NSString *addresses = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
            servers = [NSSet setWithArray:[addresses componentsSeparatedByString:@"\n"]];
        }
        SCDynamicStoreRef store = SCDynamicStoreCreate(NULL, CFSTR("wifi-wireguard"), NULL, NULL);
        if (!store) return 1;
        NSArray *keys = CFBridgingRelease(SCDynamicStoreCopyKeyList(
            store, CFSTR("^State:/Network/Service/[^/]+/DNS$")));
        if (!keys) return 1;
        for (NSString *key in keys) {
            NSDictionary *dns = readState(store, key);
            if (!dns[advertised] && !dns[saved]) continue;
            NSString *service = key.stringByDeletingLastPathComponent;
            BOOL protect = NO;
            NSString *setupKey = [@"Setup:" stringByAppendingString:[key substringFromIndex:6]];
            NSArray *configured = readState(store, setupKey)[@"ServerAddresses"];
            if (sync && configured && [servers intersectsSet:[NSSet setWithArray:configured]]) {
                for (NSString *family in @[@"/IPv4", @"/IPv6"]) {
                    NSDictionary *ip = readState(store, [service stringByAppendingString:family]);
                    if ([ip[@"InterfaceName"] hasPrefix:@"en"]) protect = YES;
                }
            }
            NSDictionary *next = adjust(dns, protect);
            if ([dns isEqual:next]) continue;
            // Do not write a stale dictionary after a concurrent network change.
            if (![dns isEqual:readState(store, key)] ||
                !SCDynamicStoreSetValue(store, (__bridge CFStringRef)key, (__bridge CFDictionaryRef)next))
                return 1;
            puts(protect ? "suspended network-advertised encrypted DNS" :
                           "restored network-advertised encrypted DNS");
        }
        CFRelease(store);
    }
}
#endif
