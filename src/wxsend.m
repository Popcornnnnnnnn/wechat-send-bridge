// wxsend — drive the official WeChat window with synthetic input events.
//
// Injection-free: this never patches, injects into, or modifies WeChat.
// It only posts CGEvent keyboard/mouse events to the logged-in window, inspects
// Accessibility metadata when trusted, and optionally verifies the active chat
// header via single-window capture + Apple Vision OCR (or AX fallback).
//
// Usage:
//   wxsend bounds | chats | header | verify <expected>
//   wxsend open <name> | send <body> | stage <body> | send-file <path...> | json
// json reads {"target","display_name","body","attachments","mode","draft_only"} on stdin.
#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>
#import <ImageIO/ImageIO.h>
#import <Vision/Vision.h>
#import <errno.h>
#import <fcntl.h>
#import <limits.h>
#import <math.h>
#import <stdlib.h>
#import <string.h>
#import <sys/file.h>
#import <sys/stat.h>
#import <time.h>
#import <unistd.h>

static const NSUInteger kMaxAttachments = 9;
static const unsigned long long kMaxAttachmentsBytes = 100ULL * 1024ULL * 1024ULL;
static const int kMaxAXDepth = 40;
static const NSUInteger kMaxAXNodes = 50000;

static double envDouble(const char *name, double fallback) {
  const char *v = getenv(name);
  if (!v || !*v) return fallback;
  char *end = NULL;
  double parsed = strtod(v, &end);
  if (end == v || !isfinite(parsed)) return fallback;
  return parsed;
}

static int envInt(const char *name, int fallback) {
  const char *v = getenv(name);
  if (!v || !*v) return fallback;
  char *end = NULL;
  long parsed = strtol(v, &end, 10);
  if (end == v) return fallback;
  return (int)parsed;
}

static BOOL envFlag(const char *name, BOOL fallback) {
  const char *v = getenv(name);
  if (!v || !*v) return fallback;
  NSString *s = [[NSString stringWithUTF8String:v]
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
      .lowercaseString;
  if (!s.length) return fallback;
  if ([s isEqualToString:@"1"] || [s isEqualToString:@"true"] ||
      [s isEqualToString:@"yes"] || [s isEqualToString:@"on"]) {
    return YES;
  }
  if ([s isEqualToString:@"0"] || [s isEqualToString:@"false"] ||
      [s isEqualToString:@"no"] || [s isEqualToString:@"off"]) {
    return NO;
  }
  return fallback;
}

static NSString *envString(const char *name, NSString *fallback) {
  const char *v = getenv(name);
  if (!v || !*v) return fallback;
  NSString *s = [NSString stringWithUTF8String:v];
  return s ?: fallback;
}

static double randUnit(void) {
  return (double)arc4random_uniform(10001) / 10000.0;
}

static void sleepJitter(useconds_t baseUs, int jitterPct) {
  if (baseUs == 0) return;
  if (jitterPct <= 0) {
    usleep(baseUs);
    return;
  }
  double span = (double)baseUs * ((double)jitterPct / 100.0);
  double offset = (randUnit() * 2.0 - 1.0) * span;
  double actual = fmax(1000.0, (double)baseUs + offset);
  usleep((useconds_t)actual);
}

static void postKeyCode(CGKeyCode code, CGEventFlags flags, int jitterPct) {
  CGEventRef d = CGEventCreateKeyboardEvent(NULL, code, true);
  CGEventRef u = CGEventCreateKeyboardEvent(NULL, code, false);
  if (d && u) {
    if (flags) {
      CGEventSetFlags(d, flags);
      CGEventSetFlags(u, flags);
    }
    CGEventPost(kCGHIDEventTap, d);
    sleepJitter(25000, jitterPct);
    CGEventPost(kCGHIDEventTap, u);
  }
  if (d) CFRelease(d);
  if (u) CFRelease(u);
}

static void clickAtJitter(double x, double y, double radius, int jitterPct) {
  double dx = (radius > 0.0) ? ((randUnit() * 2.0 - 1.0) * radius) : 0.0;
  double dy = (radius > 0.0) ? ((randUnit() * 2.0 - 1.0) * radius) : 0.0;
  CGPoint p = CGPointMake(x + dx, y + dy);
  CGEventRef mv = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, p, 0);
  CGEventRef dn = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, p, kCGMouseButtonLeft);
  CGEventRef up = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp, p, kCGMouseButtonLeft);
  if (mv) {
    CGEventPost(kCGHIDEventTap, mv);
    sleepJitter(40000, jitterPct);
  }
  if (dn && up) {
    CGEventPost(kCGHIDEventTap, dn);
    sleepJitter(90000, jitterPct);
    CGEventPost(kCGHIDEventTap, up);
  }
  if (mv) CFRelease(mv);
  if (dn) CFRelease(dn);
  if (up) CFRelease(up);
}

static void hoverAndClickJitter(double x, double y, double radius, int jitterPct) {
  double dx = (radius > 0.0) ? ((randUnit() * 2.0 - 1.0) * radius) : 0.0;
  double dy = (radius > 0.0) ? ((randUnit() * 2.0 - 1.0) * radius) : 0.0;
  CGPoint target = CGPointMake(x + dx, y + dy);
  CGPoint away = CGPointMake(fmax(0.0, target.x - 42.0), fmax(0.0, target.y - 28.0));

  CGEventRef mvAway = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, away, 0);
  if (mvAway) {
    CGEventPost(kCGHIDEventTap, mvAway);
    CFRelease(mvAway);
    sleepJitter(70000, jitterPct);
  }

  CGEventRef mv = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, target, 0);
  if (mv) {
    CGEventPost(kCGHIDEventTap, mv);
    CFRelease(mv);
    sleepJitter(110000, jitterPct);
  }

  CGEventRef dn = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, target, kCGMouseButtonLeft);
  CGEventRef up = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp, target, kCGMouseButtonLeft);
  if (dn && up) {
    CGEventPost(kCGHIDEventTap, dn);
    sleepJitter(90000, jitterPct);
    CGEventPost(kCGHIDEventTap, up);
  }
  if (dn) CFRelease(dn);
  if (up) CFRelease(up);
}

static void pasteText(NSString *s, int jitterPct) {
  NSPasteboard *pb = [NSPasteboard generalPasteboard];
  NSArray<NSPasteboardItem *> *existingItems = [pb pasteboardItems];
  NSMutableArray<NSPasteboardItem *> *savedItems = [NSMutableArray array];
  for (NSPasteboardItem *item in existingItems) {
    NSPasteboardItem *copyItem = [[NSPasteboardItem alloc] init];
    BOOL hasAny = NO;
    for (NSPasteboardType type in item.types) {
      NSData *data = [item dataForType:type];
      if (data) {
        [copyItem setData:data forType:type];
        hasAny = YES;
      }
    }
    if (hasAny) {
      [savedItems addObject:copyItem];
    }
  }

  [pb clearContents];
  [pb setString:s forType:NSPasteboardTypeString];
  NSInteger seq = [pb changeCount];
  sleepJitter(35000, jitterPct);
  postKeyCode(9, kCGEventFlagMaskCommand, jitterPct); /* Cmd+V */
  sleepJitter(150000, jitterPct);
  if ([pb changeCount] == seq) {
    [pb clearContents];
    if (savedItems.count > 0) {
      [pb writeObjects:savedItems];
    }
  }
}

static void printJsonResult(NSDictionary *obj) {
  NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
  if (data) {
    NSString *s = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    printf("%s\n", s.UTF8String);
  }
}

static int failJsonAndStderr(int exitCode, NSString *target, NSString *detail) {
  NSString *safeDetail = detail ?: @"failed";
  fprintf(stderr, "%s\n", safeDetail.UTF8String);
  printJsonResult(@{
    @"state": @"failed",
    @"target": target ?: @"",
    @"detail": safeDetail,
    @"exit_code": @(exitCode),
  });
  return exitCode;
}

static int failCommand(BOOL jsonMode, int exitCode, NSString *target, NSString *detail) {
  NSString *safeDetail = detail ?: @"failed";
  if (jsonMode) {
    return failJsonAndStderr(exitCode, target, safeDetail);
  }
  fprintf(stderr, "%s\n", safeDetail.UTF8String);
  return exitCode;
}

// ---------- Advisory flock GUI lock ----------

static double monotonicSeconds(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static BOOL ensurePrivateDirectory(NSString *dirPath, NSString **errOut) {
  if (!dirPath.length || [dirPath isEqualToString:@"."] || [dirPath isEqualToString:@"/"]) {
    return YES;
  }
  NSFileManager *fm = [NSFileManager defaultManager];
  BOOL isDir = NO;
  if ([fm fileExistsAtPath:dirPath isDirectory:&isDir]) {
    if (!isDir) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"lock parent path is not a directory: %@", dirPath];
      }
      return NO;
    }
    return YES;
  }
  NSString *parent = [dirPath stringByDeletingLastPathComponent];
  if (parent.length && ![parent isEqualToString:dirPath]) {
    if (!ensurePrivateDirectory(parent, errOut)) {
      return NO;
    }
  }
  if (mkdir(dirPath.fileSystemRepresentation, 0700) != 0) {
    if (errno == EEXIST) {
      if ([fm fileExistsAtPath:dirPath isDirectory:&isDir] && isDir) {
        return YES;
      }
    }
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"failed to create lock directory %@: %s",
                                           dirPath, strerror(errno)];
    }
    return NO;
  }
  (void)chmod(dirPath.fileSystemRepresentation, 0700);
  return YES;
}

static NSString *resolveLockPath(void) {
  NSString *fallback = [NSHomeDirectory()
      stringByAppendingPathComponent:@".local/state/wechat-send-bridge/gui.lock"];
  NSString *raw = envString("WS_GUI_LOCK_PATH", fallback);
  NSString *trimmed = [raw
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
  if (!trimmed.length) trimmed = fallback;
  return [trimmed stringByExpandingTildeInPath];
}

// Returns >= 0 fd on lock acquisition, -2 if lock disabled, -1 on error/contention.
static int acquireGuiLock(BOOL *timedOutOut, NSString **errOut) {
  if (timedOutOut) *timedOutOut = NO;
  if (envFlag("WS_GUI_LOCK_DISABLE", NO)) {
    return -2;
  }

  NSString *lockPath = resolveLockPath();
  NSString *parentDir = [lockPath stringByDeletingLastPathComponent];
  if (!ensurePrivateDirectory(parentDir, errOut)) {
    return -1;
  }

  int fd = open(lockPath.fileSystemRepresentation,
                O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0600);
  if (fd < 0) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"failed to open GUI lock %@: %s",
                                           lockPath, strerror(errno)];
    }
    return -1;
  }
  struct stat st;
  if (fstat(fd, &st) == 0 && (st.st_mode & 0777) != 0600) {
    (void)fchmod(fd, 0600);
  }

  double timeoutSec = envDouble("WS_GUI_LOCK_TIMEOUT_SEC", 30.0);
  if (timeoutSec < 0.0) timeoutSec = 0.0;
  double start = monotonicSeconds();

  for (;;) {
    if (flock(fd, LOCK_EX | LOCK_NB) == 0) {
      return fd;
    }
    if (errno == EINTR) {
      continue;
    }
    if (errno != EWOULDBLOCK && errno != EAGAIN) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"flock failed on %@: %s",
                                             lockPath, strerror(errno)];
      }
      close(fd);
      return -1;
    }
    double elapsed = monotonicSeconds() - start;
    if (elapsed >= timeoutSec) {
      if (timedOutOut) *timedOutOut = YES;
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"GUI lock busy after %.2fs (%@)",
                                             timeoutSec, lockPath];
      }
      close(fd);
      return -1;
    }
    double remaining = timeoutSec - elapsed;
    useconds_t stepUs = (remaining < 0.05) ? (useconds_t)fmax(1000.0, remaining * 1e6) : 50000;
    usleep(stepUs);
  }
}

static void releaseGuiLock(int fd) {
  if (fd >= 0) {
    (void)flock(fd, LOCK_UN);
    close(fd);
  }
}

// ---------- Window lookup & activation ----------

static BOOL findAXMainWindowForPid(pid_t targetPid, CGRect *rectOut) {
  if (targetPid <= 0 || !AXIsProcessTrusted()) return NO;
  AXUIElementRef app = AXUIElementCreateApplication(targetPid);
  if (!app) return NO;
  CFTypeRef winsVal = NULL;
  AXError err = AXUIElementCopyAttributeValue(app, kAXWindowsAttribute, &winsVal);
  CFRelease(app);
  if (err != kAXErrorSuccess || !winsVal || CFGetTypeID(winsVal) != CFArrayGetTypeID()) {
    if (winsVal) CFRelease(winsVal);
    return NO;
  }
  NSArray *wins = (__bridge_transfer NSArray *)winsVal;
  BOOL found = NO;
  double bestArea = 0.0;
  CGRect best = CGRectZero;
  for (id item in wins) {
    AXUIElementRef w = (__bridge AXUIElementRef)item;
    CFTypeRef minVal = NULL;
    if (AXUIElementCopyAttributeValue(w, kAXMinimizedAttribute, &minVal) == kAXErrorSuccess && minVal) {
      BOOL isMin = (CFGetTypeID(minVal) == CFBooleanGetTypeID()) && CFBooleanGetValue((CFBooleanRef)minVal);
      CFRelease(minVal);
      if (isMin) continue;
    }
    CFTypeRef subVal = NULL;
    if (AXUIElementCopyAttributeValue(w, kAXSubroleAttribute, &subVal) == kAXErrorSuccess && subVal) {
      NSString *sub = (CFGetTypeID(subVal) == CFStringGetTypeID()) ? (__bridge NSString *)subVal : nil;
      BOOL isStandard = !sub.length || [sub isEqualToString:@"AXStandardWindow"];
      CFRelease(subVal);
      if (!isStandard) continue;
    }
    CFTypeRef posVal = NULL, sizeVal = NULL;
    CGPoint pt = CGPointZero;
    CGSize sz = CGSizeZero;
    BOOL hasPos = (AXUIElementCopyAttributeValue(w, kAXPositionAttribute, &posVal) == kAXErrorSuccess &&
                   posVal && CFGetTypeID(posVal) == AXValueGetTypeID() &&
                   AXValueGetValue((AXValueRef)posVal, kAXValueCGPointType, &pt));
    if (posVal) CFRelease(posVal);
    BOOL hasSize = (AXUIElementCopyAttributeValue(w, kAXSizeAttribute, &sizeVal) == kAXErrorSuccess &&
                    sizeVal && CFGetTypeID(sizeVal) == AXValueGetTypeID() &&
                    AXValueGetValue((AXValueRef)sizeVal, kAXValueCGSizeType, &sz));
    if (sizeVal) CFRelease(sizeVal);
    if (!hasPos || !hasSize || sz.width < 400.0 || sz.height < 300.0) continue;
    double area = sz.width * sz.height;
    if (area > bestArea) {
      bestArea = area;
      best = CGRectMake(pt.x, pt.y, sz.width, sz.height);
      found = YES;
    }
  }
  if (found && rectOut) *rectOut = best;
  return found;
}

static BOOL isWeChatApp(NSRunningApplication *app, NSString *expectedBundleId) {
  if (!app || app.terminated) return NO;
  NSString *bid = app.bundleIdentifier ?: @"";
  if (expectedBundleId.length > 0) {
    return [bid isEqualToString:expectedBundleId];
  }
  if ([bid isEqualToString:@"com.tencent.xinWeChat"]) return YES;
  NSString *name = app.localizedName ?: @"";
  NSString *exe = app.executableURL.lastPathComponent ?: @"";
  return [name isEqualToString:@"WeChat"] || [name isEqualToString:@"Weixin"] ||
         [exe isEqualToString:@"WeChat"] || [exe isEqualToString:@"Weixin"];
}

static BOOL resolveRequestedTargetPid(pid_t *targetPidOut, BOOL *explicitOut) {
  if (explicitOut) *explicitOut = NO;
  if (targetPidOut) *targetPidOut = 0;
  NSString *bundleId = envString("WS_BUNDLE_ID", @"");
  int envPid = envInt("WS_PID", 0);
  if (envPid > 0) {
    if (explicitOut) *explicitOut = YES;
    NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:(pid_t)envPid];
    if (!isWeChatApp(app, bundleId)) return NO;
    if (targetPidOut) *targetPidOut = (pid_t)envPid;
    return YES;
  }
  if (bundleId.length > 0) {
    if (explicitOut) *explicitOut = YES;
    NSArray<NSRunningApplication *> *apps =
        [NSRunningApplication runningApplicationsWithBundleIdentifier:bundleId];
    NSMutableArray<NSRunningApplication *> *alive = [NSMutableArray array];
    for (NSRunningApplication *a in apps) {
      if (!a.terminated) [alive addObject:a];
    }
    if (alive.count != 1) return NO;
    if (targetPidOut) *targetPidOut = alive[0].processIdentifier;
    return YES;
  }
  return YES;
}

// Find the main WeChat window (owner "Weixin"/"WeChat", layer 0, largest; supports WS_PID/WS_BUNDLE_ID & AX fallback).
static int findWeChat(CGRect *rect, pid_t *pid, int *widOut) {
  pid_t targetPid = 0;
  BOOL hasExplicitTarget = NO;
  if (!resolveRequestedTargetPid(&targetPid, &hasExplicitTarget)) {
    return 0;
  }

  CFArrayRef list = CGWindowListCopyWindowInfo(
      kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
  int found = 0;
  double bestArea = 0;
  CGRect best = CGRectZero;
  pid_t bestPid = 0;
  int bestWid = 0;
  int foundSmall = 0;
  double bestSmallArea = 0;
  CGRect bestSmall = CGRectZero;
  pid_t bestSmallPid = 0;
  int bestSmallWid = 0;
  if (list) {
    for (CFIndex i = 0; i < CFArrayGetCount(list); i++) {
      NSDictionary *d = (__bridge NSDictionary *)CFArrayGetValueAtIndex(list, i);
      pid_t wpid = (pid_t)[d[(__bridge id)kCGWindowOwnerPID] intValue];
      if (hasExplicitTarget) {
        if (wpid != targetPid) continue;
      } else {
        NSString *owner = d[(__bridge id)kCGWindowOwnerName];
        if (!owner) continue;
        if (!([owner isEqualToString:@"Weixin"] || [owner isEqualToString:@"WeChat"] ||
              [owner containsString:@"WeChat"] || [owner containsString:@"Weixin"]))
          continue;
      }
      NSNumber *layer = d[(__bridge id)kCGWindowLayer];
      if (layer && layer.intValue != 0) continue;
      CGRect r;
      if (!CGRectMakeWithDictionaryRepresentation(
              (__bridge CFDictionaryRef)d[(__bridge id)kCGWindowBounds], &r))
        continue;
      double area = r.size.width * r.size.height;
      if (r.size.width >= 400.0 && r.size.height >= 300.0) {
        if (area > bestArea) {
          bestArea = area;
          best = r;
          bestPid = wpid;
          bestWid = (int)[d[(__bridge id)kCGWindowNumber] intValue];
          found = 1;
        }
      } else if (area > bestSmallArea) {
        bestSmallArea = area;
        bestSmall = r;
        bestSmallPid = wpid;
        bestSmallWid = (int)[d[(__bridge id)kCGWindowNumber] intValue];
        foundSmall = 1;
      }
    }
    CFRelease(list);
  }
  if (!found) {
    pid_t axPid = targetPid;
    if (!hasExplicitTarget) {
      NSArray<NSRunningApplication *> *apps =
          [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.tencent.xinWeChat"];
      if (apps.count == 1 && !apps[0].terminated) {
        axPid = apps[0].processIdentifier;
      }
    }
    CGRect axRect = CGRectZero;
    if (axPid > 0 && findAXMainWindowForPid(axPid, &axRect)) {
      best = axRect;
      bestPid = axPid;
      bestWid = 0;
      found = 1;
    } else if (foundSmall) {
      best = bestSmall;
      bestPid = bestSmallPid;
      bestWid = bestSmallWid;
      found = 1;
    }
  }
  if (found) {
    *rect = best;
    *pid = bestPid;
    if (widOut) *widOut = bestWid;
  }
  return found;
}

static void activateApp(pid_t pid) {
  NSRunningApplication *app =
      [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
  if (!app) return;
  if (AXIsProcessTrusted()) {
    AXUIElementRef axApp = AXUIElementCreateApplication(pid);
    if (axApp) {
      AXUIElementSetAttributeValue(axApp, kAXFrontmostAttribute, kCFBooleanTrue);
      CFTypeRef winsVal = NULL;
      if (AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute, &winsVal) == kAXErrorSuccess &&
          winsVal && CFGetTypeID(winsVal) == CFArrayGetTypeID()) {
        NSArray *wins = (__bridge_transfer NSArray *)winsVal;
        for (id item in wins) {
          AXUIElementPerformAction((__bridge AXUIElementRef)item, kAXRaiseAction);
        }
      } else if (winsVal) {
        CFRelease(winsVal);
      }
      CFRelease(axApp);
    }
  }
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
  [app activateWithOptions:NSApplicationActivateIgnoringOtherApps];
#pragma clang diagnostic pop
}

// ---------- Title normalization & matching ----------

static NSString *normalizeTitle(NSString *s) {
  if (!s) return @"";
  NSString *trimmed = [s
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
  if (!trimmed.length) return @"";
  NSRegularExpression *groupSuffix = [NSRegularExpression
      regularExpressionWithPattern:@"\\s*[\\(（]\\d+[\\)）]\\s*$"
                           options:0
                             error:nil];
  NSString *noCount = [groupSuffix
      stringByReplacingMatchesInString:trimmed
                               options:0
                                 range:NSMakeRange(0, trimmed.length)
                          withTemplate:@""];
  NSRegularExpression *multiWs = [NSRegularExpression
      regularExpressionWithPattern:@"\\s+"
                           options:0
                             error:nil];
  NSString *collapsed = [multiWs
      stringByReplacingMatchesInString:noCount
                               options:0
                                 range:NSMakeRange(0, noCount.length)
                          withTemplate:@" "];
  return [[collapsed stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
      lowercaseString];
}

static BOOL headerMatches(NSString *observed, NSString *expected) {
  NSString *normExp = normalizeTitle(expected);
  NSString *normAll = normalizeTitle(observed);
  if (!normExp.length || !normAll.length) return NO;
  if ([normAll isEqualToString:normExp]) return YES;
  NSArray<NSString *> *lines = [observed
      componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]];
  for (NSString *line in lines) {
    NSString *nl = normalizeTitle(line);
    if (!nl.length) continue;
    if ([nl isEqualToString:normExp]) return YES;
  }
  return NO;
}

static NSString *firstNonEmptyLine(NSString *s) {
  if (!s.length) return @"";
  NSArray<NSString *> *lines = [s
      componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]];
  for (NSString *line in lines) {
    NSString *trimmed = [line
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (trimmed.length > 0) return trimmed;
  }
  return @"";
}

// ---------- AX tree inspection & helpers ----------

@interface WXSessionRow : NSObject
@property(nonatomic, copy) NSString *idSuffix;
@property(nonatomic, copy) NSString *firstLine;
@property(nonatomic, copy) NSString *displayName;
@property(nonatomic, copy) NSString *rawTitle;
@property(nonatomic, assign) BOOL selected;
@property(nonatomic, assign) CGRect rect;
@end

@implementation WXSessionRow
@end

@interface WXTextItem : NSObject
@property(nonatomic, copy) NSString *text;
@property(nonatomic, assign) CGRect rect;
@end

@implementation WXTextItem
@end

@interface WXAXSnapshot : NSObject
@property(nonatomic, strong) NSMutableArray<WXSessionRow *> *sessions;
@property(nonatomic, strong) NSMutableArray<WXTextItem *> *staticTexts;
@property(nonatomic, strong) NSMutableArray<NSValue *> *textAreas;
@property(nonatomic, strong) NSMutableArray<NSValue *> *openPanelLists;
@property(nonatomic, assign) BOOL hasChatMessageList;
@property(nonatomic, assign) BOOL hasOpenPanel;
@property(nonatomic, assign) NSUInteger visitedNodes;
@end

@implementation WXAXSnapshot
- (instancetype)init {
  if ((self = [super init])) {
    _sessions = [NSMutableArray array];
    _staticTexts = [NSMutableArray array];
    _textAreas = [NSMutableArray array];
    _openPanelLists = [NSMutableArray array];
  }
  return self;
}
@end

static BOOL axIsErrorValue(CFTypeRef val) {
  if (!val) return YES;
  CFTypeID tid = CFGetTypeID(val);
  if (tid == CFNullGetTypeID()) return YES;
  if (tid == AXValueGetTypeID() && AXValueGetType((AXValueRef)val) == kAXValueAXErrorType) {
    return YES;
  }
  return NO;
}

static NSString *axStringValue(CFTypeRef val) {
  if (axIsErrorValue(val)) return nil;
  if (CFGetTypeID(val) == CFStringGetTypeID()) {
    return (__bridge NSString *)val;
  }
  return nil;
}

static BOOL axBoolValue(CFTypeRef val) {
  if (axIsErrorValue(val)) return NO;
  CFTypeID tid = CFGetTypeID(val);
  if (tid == CFBooleanGetTypeID()) {
    return CFBooleanGetValue((CFBooleanRef)val) ? YES : NO;
  }
  if (tid == CFNumberGetTypeID()) {
    return [(__bridge NSNumber *)val boolValue];
  }
  return NO;
}

static BOOL axPointValue(CFTypeRef val, CGPoint *outPt) {
  if (axIsErrorValue(val)) return NO;
  if (CFGetTypeID(val) == AXValueGetTypeID() &&
      AXValueGetType((AXValueRef)val) == kAXValueCGPointType) {
    return AXValueGetValue((AXValueRef)val, kAXValueCGPointType, outPt) ? YES : NO;
  }
  return NO;
}

static BOOL axSizeValue(CFTypeRef val, CGSize *outSz) {
  if (axIsErrorValue(val)) return NO;
  if (CFGetTypeID(val) == AXValueGetTypeID() &&
      AXValueGetType((AXValueRef)val) == kAXValueCGSizeType) {
    return AXValueGetValue((AXValueRef)val, kAXValueCGSizeType, outSz) ? YES : NO;
  }
  return NO;
}

static NSArray *axArrayValue(CFTypeRef val) {
  if (axIsErrorValue(val)) return nil;
  if (CFGetTypeID(val) == CFArrayGetTypeID()) {
    return (__bridge NSArray *)val;
  }
  return nil;
}

static void walkAXElement(AXUIElementRef element, int depth, BOOL inOpenDialog,
                          CFArrayRef attrNames, CFMutableSetRef visited, WXAXSnapshot *snap) {
  if (!element || depth > kMaxAXDepth || snap.visitedNodes >= kMaxAXNodes) {
    return;
  }
  if (visited) {
    if (CFSetContainsValue(visited, element)) {
      return;
    }
    CFSetAddValue(visited, element);
  }
  snap.visitedNodes += 1;

  CFArrayRef values = NULL;
  AXError err = AXUIElementCopyMultipleAttributeValues(element, attrNames, 0, &values);
  if (err != kAXErrorSuccess || !values) {
    if (values) CFRelease(values);
    return;
  }
  if (CFArrayGetCount(values) < 9) {
    CFRelease(values);
    return;
  }

  NSString *role = axStringValue(CFArrayGetValueAtIndex(values, 0));
  NSString *subrole = axStringValue(CFArrayGetValueAtIndex(values, 1));
  NSString *ident = axStringValue(CFArrayGetValueAtIndex(values, 2));
  NSString *title = axStringValue(CFArrayGetValueAtIndex(values, 3));
  NSString *axVal = axStringValue(CFArrayGetValueAtIndex(values, 4));
  CGPoint pos = CGPointZero;
  CGSize sz = CGSizeZero;
  BOOL hasPos = axPointValue(CFArrayGetValueAtIndex(values, 5), &pos);
  BOOL hasSz = axSizeValue(CFArrayGetValueAtIndex(values, 6), &sz);
  BOOL selected = axBoolValue(CFArrayGetValueAtIndex(values, 7));
  NSArray *children = axArrayValue(CFArrayGetValueAtIndex(values, 8));
  CGRect rect = (hasPos && hasSz) ? CGRectMake(pos.x, pos.y, sz.width, sz.height) : CGRectZero;

  if (role && [role isEqualToString:(__bridge NSString *)kAXMenuBarRole]) {
    CFRelease(values);
    return;
  }

  BOOL childInOpenDialog = inOpenDialog;
  BOOL isOpenWindowTitle =
      title && ([title isEqualToString:@"Open"] || [title isEqualToString:@"打开"] ||
                [title isEqualToString:@"选取"] || [title isEqualToString:@"选择文件"]);
  if ([role isEqualToString:@"AXSheet"] ||
      [subrole isEqualToString:@"AXDialog"] ||
      [subrole isEqualToString:@"AXOpenPanel"] ||
      ([role isEqualToString:(__bridge NSString *)kAXWindowRole] && isOpenWindowTitle)) {
    childInOpenDialog = YES;
    snap.hasOpenPanel = YES;
  }

  if (ident && [ident hasPrefix:@"session_item_"]) {
    NSString *suffix = [[ident substringFromIndex:[@"session_item_" length]]
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    NSString *firstLine = firstNonEmptyLine(title);
    WXSessionRow *row = [[WXSessionRow alloc] init];
    row.idSuffix = suffix ?: @"";
    row.firstLine = firstLine ?: @"";
    row.displayName = row.idSuffix.length ? row.idSuffix : row.firstLine;
    row.rawTitle = title ?: @"";
    row.selected = selected;
    row.rect = rect;
    [snap.sessions addObject:row];
    CFRelease(values);
    return;
  }

  BOOL isChatList = [role isEqualToString:(__bridge NSString *)kAXListRole] &&
                    [ident isEqualToString:@"chat_message_list"];
  if (isChatList) {
    snap.hasChatMessageList = YES;
    CFRelease(values);
    return;
  }

  if ([role isEqualToString:(__bridge NSString *)kAXStaticTextRole] &&
      hasPos && hasSz && sz.width > 0.0 && sz.height > 0.0) {
    NSString *txt = axVal.length ? axVal : title;
    NSString *trimmed = [txt
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (trimmed.length > 0) {
      WXTextItem *item = [[WXTextItem alloc] init];
      item.text = trimmed;
      item.rect = rect;
      [snap.staticTexts addObject:item];
    }
  }

  if ([role isEqualToString:(__bridge NSString *)kAXTextAreaRole] &&
      hasPos && hasSz && sz.width > 20.0 && sz.height > 15.0) {
    [snap.textAreas addObject:[NSValue valueWithRect:rect]];
  }

  if (childInOpenDialog && hasPos && hasSz && sz.width > 40.0 && sz.height > 40.0 &&
      ([role isEqualToString:@"AXOutline"] ||
       [role isEqualToString:@"AXBrowser"] ||
       [role isEqualToString:@"AXTable"])) {
    [snap.openPanelLists addObject:[NSValue valueWithRect:rect]];
  }

  if (depth == 0) {
    NSMutableArray *roots = [NSMutableArray array];
    CFTypeRef winVal = NULL;
    if (AXUIElementCopyAttributeValue(element, kAXWindowsAttribute, &winVal) == kAXErrorSuccess &&
        winVal) {
      NSArray *wins = axArrayValue(winVal);
      for (id w in wins) {
        [roots addObject:w];
      }
      CFRelease(winVal);
    }
    for (id ch in children) {
      BOOL dup = NO;
      for (id existing in roots) {
        if (CFEqual((__bridge CFTypeRef)existing, (__bridge CFTypeRef)ch)) {
          dup = YES;
          break;
        }
      }
      if (!dup) [roots addObject:ch];
    }
    for (id rootChild in roots) {
      walkAXElement((__bridge AXUIElementRef)rootChild, depth + 1, childInOpenDialog,
                    attrNames, visited, snap);
    }
  } else {
    for (id ch in children) {
      walkAXElement((__bridge AXUIElementRef)ch, depth + 1, childInOpenDialog,
                    attrNames, visited, snap);
    }
  }

  CFRelease(values);
}

static WXAXSnapshot *collectAXSnapshot(pid_t pid) {
  if (!AXIsProcessTrusted()) return nil;
  AXUIElementRef app = AXUIElementCreateApplication(pid);
  if (!app) return nil;
  (void)AXUIElementSetMessagingTimeout(app, 2.0f);

  NSArray *attrs = @[
    (__bridge NSString *)kAXRoleAttribute,
    (__bridge NSString *)kAXSubroleAttribute,
    (__bridge NSString *)kAXIdentifierAttribute,
    (__bridge NSString *)kAXTitleAttribute,
    (__bridge NSString *)kAXValueAttribute,
    (__bridge NSString *)kAXPositionAttribute,
    (__bridge NSString *)kAXSizeAttribute,
    (__bridge NSString *)kAXSelectedAttribute,
    (__bridge NSString *)kAXChildrenAttribute,
  ];

  CFMutableSetRef visited = CFSetCreateMutable(kCFAllocatorDefault, 0, &kCFTypeSetCallBacks);
  WXAXSnapshot *snap = [[WXAXSnapshot alloc] init];
  walkAXElement(app, 0, NO, (__bridge CFArrayRef)attrs, visited, snap);
  if (visited) CFRelease(visited);
  CFRelease(app);
  return snap;
}

static NSString *headerStaticTextFromSnapshot(WXAXSnapshot *snap, CGRect winRect,
                                              CGRect headerBoxPts) {
  if (!snap || CGRectIsEmpty(winRect) || snap.staticTexts.count == 0) {
    return nil;
  }
  CGRect headerScreen = CGRectMake(winRect.origin.x + headerBoxPts.origin.x,
                                   winRect.origin.y + headerBoxPts.origin.y,
                                   headerBoxPts.size.width,
                                   headerBoxPts.size.height);
  CGRect expanded = CGRectInset(headerScreen, -24.0, -16.0);
  NSMutableArray<WXTextItem *> *inBox = [NSMutableArray array];
  for (WXTextItem *item in snap.staticTexts) {
    CGPoint center = CGPointMake(CGRectGetMidX(item.rect), CGRectGetMidY(item.rect));
    if (CGRectContainsPoint(expanded, center)) {
      [inBox addObject:item];
    }
  }
  if (inBox.count == 0) return nil;

  [inBox sortUsingComparator:^NSComparisonResult(WXTextItem *a, WXTextItem *b) {
    if (fabs(a.rect.origin.y - b.rect.origin.y) > 6.0) {
      return (a.rect.origin.y < b.rect.origin.y) ? NSOrderedAscending : NSOrderedDescending;
    }
    if (a.rect.origin.x < b.rect.origin.x) return NSOrderedAscending;
    if (a.rect.origin.x > b.rect.origin.x) return NSOrderedDescending;
    return NSOrderedSame;
  }];
  NSMutableArray<NSString *> *lines = [NSMutableArray array];
  for (WXTextItem *item in inBox) {
    if (![lines containsObject:item.text]) {
      [lines addObject:item.text];
    }
  }
  return lines.count > 0 ? [lines componentsJoinedByString:@"\n"] : nil;
}

static NSString *axHeaderTitleWithContext(pid_t pid, CGRect winRect, CGRect headerBoxPts,
                                          NSString **errOut) {
  if (!AXIsProcessTrusted()) {
    if (errOut) *errOut = @"Accessibility permission required for AX header check";
    return nil;
  }
  WXAXSnapshot *snap = collectAXSnapshot(pid);
  if (!snap) {
    if (errOut) *errOut = @"failed to inspect AX tree";
    return nil;
  }

  NSString *staticHdr = headerStaticTextFromSnapshot(snap, winRect, headerBoxPts);
  if (staticHdr.length) {
    return staticHdr;
  }

  for (WXSessionRow *row in snap.sessions) {
    if (row.selected) {
      NSMutableArray<NSString *> *candidates = [NSMutableArray array];
      if (row.firstLine.length) [candidates addObject:row.firstLine];
      if (row.idSuffix.length && ![candidates containsObject:row.idSuffix]) {
        [candidates addObject:row.idSuffix];
      }
      if (candidates.count > 0) {
        return [candidates componentsJoinedByString:@"\n"];
      }
    }
  }

  if (errOut) *errOut = @"no active chat header found in AX tree";
  return nil;
}

__attribute__((unused))
static NSString *axHeaderTitle(pid_t pid) {
  CGRect winRect = CGRectZero;
  pid_t foundPid = 0;
  if (!findWeChat(&winRect, &foundPid, NULL) || foundPid != pid) {
    winRect = CGRectZero;
  }
  CGRect headerBox = CGRectMake(
      envDouble("WS_HEADER_DX", 310.0),
      envDouble("WS_HEADER_DY", 8.0),
      envDouble("WS_HEADER_W", 520.0),
      envDouble("WS_HEADER_H", 56.0));
  return axHeaderTitleWithContext(pid, winRect, headerBox, NULL);
}

static BOOL sessionRowMatchesTarget(WXSessionRow *row, NSString *targetName) {
  NSString *normTarget = normalizeTitle(targetName);
  if (!normTarget.length) return NO;
  NSString *ns = normalizeTitle(row.idSuffix);
  NSString *nf = normalizeTitle(row.firstLine);
  return (ns.length && [ns isEqualToString:normTarget]) ||
         (nf.length && [nf isEqualToString:normTarget]);
}

static BOOL waitForChatSelection(pid_t pid, CGRect winRect, CGRect headerBox,
                                 NSString *targetName, int maxAttempts, useconds_t sleepUs) {
  for (int attempt = 0; attempt < maxAttempts; attempt++) {
    WXAXSnapshot *snap = collectAXSnapshot(pid);
    if (snap && snap.hasChatMessageList) {
      BOOL selectedMatch = NO;
      for (WXSessionRow *row in snap.sessions) {
        if (row.selected && sessionRowMatchesTarget(row, targetName)) {
          selectedMatch = YES;
          break;
        }
      }
      if (selectedMatch) {
        return YES;
      }
      NSString *staticHdr = headerStaticTextFromSnapshot(snap, winRect, headerBox);
      if (staticHdr.length && headerMatches(staticHdr, targetName)) {
        return YES;
      }
    }
    if (attempt + 1 < maxAttempts) {
      usleep(sleepUs);
    }
  }
  return NO;
}

static BOOL findInputTextAreaPoint(pid_t pid, CGRect winRect, CGPoint *ptOut) {
  WXAXSnapshot *snap = collectAXSnapshot(pid);
  if (!snap || snap.textAreas.count == 0) return NO;

  CGRect bestRect = CGRectZero;
  BOOL hasBest = NO;
  double bestScore = -1e9;
  for (NSValue *v in snap.textAreas) {
    CGRect tr = [v rectValue];
    CGPoint c = CGPointMake(CGRectGetMidX(tr), CGRectGetMidY(tr));
    if (!CGRectContainsPoint(winRect, c)) continue;
    // Prefer lower-right chat composer text areas over any upper/sidebar fields.
    double score = c.y;
    if (c.x > winRect.origin.x + 200.0) score += 10000.0;
    if (c.y > winRect.origin.y + winRect.size.height * 0.45) score += 5000.0;
    if (score > bestScore) {
      bestScore = score;
      bestRect = tr;
      hasBest = YES;
    }
  }
  if (!hasBest) return NO;
  *ptOut = CGPointMake(CGRectGetMidX(bestRect), CGRectGetMidY(bestRect));
  return YES;
}

// ---------- Capture & Vision OCR ----------

static NSString *createTempPngPath(void) {
  NSString *dir = NSTemporaryDirectory();
  NSString *tmpl = [dir stringByAppendingPathComponent:@"wxsend-hdr-XXXXXX.png"];
  char *buf = strdup(tmpl.fileSystemRepresentation);
  if (!buf) return nil;
  int fd = mkstemps(buf, 4);
  if (fd < 0) {
    free(buf);
    return nil;
  }
  close(fd);
  NSString *path = [[NSFileManager defaultManager]
      stringWithFileSystemRepresentation:buf
                                  length:strlen(buf)];
  free(buf);
  return path;
}

static BOOL imageHasVisibleVariance(CGImageRef img) {
  if (!img) return NO;
  size_t w = CGImageGetWidth(img);
  size_t h = CGImageGetHeight(img);
  if (w < 2 || h < 2) return NO;

  size_t sampleW = (w > 256) ? 256 : w;
  size_t sampleH = (h > 64) ? 64 : h;
  size_t bytesPerRow = sampleW * 4;
  uint8_t *buf = calloc(sampleH, bytesPerRow);
  if (!buf) return NO;

  CGColorSpaceRef cs = CGColorSpaceCreateDeviceRGB();
  CGContextRef ctx = CGBitmapContextCreate(
      buf, sampleW, sampleH, 8, bytesPerRow, cs,
      (CGBitmapInfo)kCGImageAlphaPremultipliedLast);
  CGColorSpaceRelease(cs);
  if (!ctx) {
    free(buf);
    return NO;
  }
  CGContextSetInterpolationQuality(ctx, kCGInterpolationLow);
  CGContextDrawImage(ctx, CGRectMake(0, 0, (CGFloat)sampleW, (CGFloat)sampleH), img);
  CGContextRelease(ctx);

  uint8_t minR = 255, minG = 255, minB = 255;
  uint8_t maxR = 0, maxG = 0, maxB = 0, maxA = 0;
  size_t total = sampleW * sampleH;
  for (size_t i = 0; i < total; i++) {
    uint8_t r = buf[i * 4 + 0];
    uint8_t g = buf[i * 4 + 1];
    uint8_t b = buf[i * 4 + 2];
    uint8_t a = buf[i * 4 + 3];
    if (r < minR) minR = r;
    if (g < minG) minG = g;
    if (b < minB) minB = b;
    if (r > maxR) maxR = r;
    if (g > maxG) maxG = g;
    if (b > maxB) maxB = b;
    if (a > maxA) maxA = a;
  }
  free(buf);

  if (maxA == 0) return NO;
  int spanR = (int)maxR - (int)minR;
  int spanG = (int)maxG - (int)minG;
  int spanB = (int)maxB - (int)minB;
  return (spanR > 2 || spanG > 2 || spanB > 2);
}

static CGImageRef captureScreenRectRegion(CGRect screenRect, NSString *regionLabel,
                                          NSString **errOut) {
  NSString *tmpPath = createTempPngPath();
  if (!tmpPath) {
    if (errOut) *errOut = @"failed to allocate temporary screenshot path";
    return NULL;
  }
  NSString *rectArg = [NSString stringWithFormat:@"%.0f,%.0f,%.0f,%.0f",
                                                 floor(screenRect.origin.x),
                                                 floor(screenRect.origin.y),
                                                 ceil(screenRect.size.width),
                                                 ceil(screenRect.size.height)];
  NSTask *task = [[NSTask alloc] init];
  task.executableURL = [NSURL fileURLWithPath:@"/usr/sbin/screencapture"];
  task.arguments = @[@"-x", @"-R", rectArg, tmpPath];
  task.standardOutput = [NSFileHandle fileHandleWithNullDevice];
  NSPipe *errPipe = [NSPipe pipe];
  task.standardError = errPipe;
  NSError *launchErr = nil;
  if (![task launchAndReturnError:&launchErr]) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"screencapture -R launch failed: %@",
                                           launchErr.localizedDescription ?: @"unknown"];
    }
    unlink(tmpPath.fileSystemRepresentation);
    return NULL;
  }
  NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
  [task waitUntilExit];
  NSString *scErr = [[[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding]
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
  if (task.terminationStatus != 0) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"screencapture -R failed (exit %d%@)",
                                           task.terminationStatus,
                                           scErr.length ? [NSString stringWithFormat:@": %@", scErr] : @""];
    }
    unlink(tmpPath.fileSystemRepresentation);
    return NULL;
  }
  NSData *pngData = [NSData dataWithContentsOfFile:tmpPath];
  unlink(tmpPath.fileSystemRepresentation);
  NSDictionary *imgOpts = @{(__bridge id)kCGImageSourceShouldCacheImmediately: @YES};
  CGImageSourceRef src = pngData.length ? CGImageSourceCreateWithData((__bridge CFDataRef)pngData, NULL) : NULL;
  CGImageRef img = src ? CGImageSourceCreateImageAtIndex(src, 0, (__bridge CFDictionaryRef)imgOpts) : NULL;
  if (src) CFRelease(src);
  NSString *label = regionLabel.length ? regionLabel : @"window";
  if (!img) {
    if (errOut) *errOut = [NSString stringWithFormat:@"screen region capture returned empty %@ image", label];
    return NULL;
  }
  if (!imageHasVisibleVariance(img)) {
    CGImageRelease(img);
    if (errOut) *errOut = [NSString stringWithFormat:@"captured %@ image is blank/uniform", label];
    return NULL;
  }
  return img;
}

static CGImageRef captureWindowRegion(int wid, CGRect winRect, CGRect regionPts,
                                      NSString *regionLabel, CGRect *clampedPtsOut,
                                      NSString **errOut) {
  if (winRect.size.width <= 0.0 || winRect.size.height <= 0.0) {
    if (errOut) *errOut = @"invalid WeChat window bounds";
    return NULL;
  }

  double cx = fmax(0.0, fmin(regionPts.origin.x, fmax(0.0, winRect.size.width - 1.0)));
  double cy = fmax(0.0, fmin(regionPts.origin.y, fmax(0.0, winRect.size.height - 1.0)));
  double cw = fmax(1.0, fmin(regionPts.size.width, winRect.size.width - cx));
  double ch = fmax(1.0, fmin(regionPts.size.height, winRect.size.height - cy));
  if (clampedPtsOut) {
    *clampedPtsOut = CGRectMake(cx, cy, cw, ch);
  }

  if (wid <= 0) {
    CGRect screenRect = CGRectMake(winRect.origin.x + cx, winRect.origin.y + cy, cw, ch);
    return captureScreenRectRegion(screenRect, regionLabel, errOut);
  }

  NSString *tmpPath = createTempPngPath();
  if (!tmpPath) {
    if (errOut) *errOut = @"failed to allocate temporary screenshot path";
    return NULL;
  }

  NSTask *task = [[NSTask alloc] init];
  task.executableURL = [NSURL fileURLWithPath:@"/usr/sbin/screencapture"];
  task.arguments = @[@"-x", @"-o", @"-l", [NSString stringWithFormat:@"%d", wid], tmpPath];
  task.standardOutput = [NSFileHandle fileHandleWithNullDevice];
  NSPipe *errPipe = [NSPipe pipe];
  task.standardError = errPipe;
  NSError *launchErr = nil;
  if (![task launchAndReturnError:&launchErr]) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"screencapture launch failed: %@",
                                           launchErr.localizedDescription ?: @"unknown"];
    }
    unlink(tmpPath.fileSystemRepresentation);
    return NULL;
  }
  NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
  [task waitUntilExit];
  NSString *scErr = [[[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding]
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];

  if (task.terminationStatus != 0) {
    unlink(tmpPath.fileSystemRepresentation);
    CGRect screenRect = CGRectMake(winRect.origin.x + cx, winRect.origin.y + cy, cw, ch);
    CGImageRef fallback = captureScreenRectRegion(screenRect, regionLabel, errOut);
    if (fallback) return fallback;
    if (errOut && (!*errOut || !(*errOut).length)) {
      *errOut = [NSString stringWithFormat:@"screencapture failed (exit %d%@) — check Screen Recording permission",
                                           task.terminationStatus,
                                           scErr.length ? [NSString stringWithFormat:@": %@", scErr] : @""];
    }
    return NULL;
  }

  NSData *pngData = [NSData dataWithContentsOfFile:tmpPath];
  unlink(tmpPath.fileSystemRepresentation);
  NSDictionary *imgOpts = @{(__bridge id)kCGImageSourceShouldCacheImmediately: @YES};
  CGImageSourceRef src = pngData.length ? CGImageSourceCreateWithData((__bridge CFDataRef)pngData, NULL) : NULL;
  CGImageRef fullImg = src ? CGImageSourceCreateImageAtIndex(src, 0, (__bridge CFDictionaryRef)imgOpts) : NULL;
  if (src) CFRelease(src);

  if (!fullImg) {
    CGRect screenRect = CGRectMake(winRect.origin.x + cx, winRect.origin.y + cy, cw, ch);
    return captureScreenRectRegion(screenRect, regionLabel, errOut);
  }

  size_t imgW = CGImageGetWidth(fullImg);
  size_t imgH = CGImageGetHeight(fullImg);
  double sx = (double)imgW / winRect.size.width;
  double sy = (double)imgH / winRect.size.height;

  CGRect cropPx = CGRectIntersection(
      CGRectMake(cx * sx, cy * sy, cw * sx, ch * sy),
      CGRectMake(0.0, 0.0, (double)imgW, (double)imgH));
  CGImageRef cropped = CGRectIsEmpty(cropPx) ? NULL : CGImageCreateWithImageInRect(fullImg, cropPx);
  CGImageRelease(fullImg);

  NSString *label = regionLabel.length ? regionLabel : @"window";
  if (!cropped) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"failed to crop chat %@ region", label];
    }
    return NULL;
  }

  if (!imageHasVisibleVariance(cropped)) {
    CGImageRelease(cropped);
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"captured %@ image is blank/uniform (non-shareable window)",
                                           label];
    }
    return NULL;
  }
  return cropped;
}

static NSArray<WXTextItem *> *recognizeTextItemsInRegion(int wid, CGRect winRect, CGRect regionPts,
                                                         NSString *regionLabel, NSString **errOut) {
  CGRect clampedPts = CGRectZero;
  CGImageRef cropped =
      captureWindowRegion(wid, winRect, regionPts, regionLabel, &clampedPts, errOut);
  if (!cropped) {
    return nil;
  }

  VNRecognizeTextRequest *req = [[VNRecognizeTextRequest alloc] init];
  req.recognitionLevel = VNRequestTextRecognitionLevelAccurate;
  req.usesLanguageCorrection = NO;
  req.recognitionLanguages = @[@"zh-Hans", @"zh-Hant", @"en-US"];

  VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithCGImage:cropped options:@{}];
  NSError *vnErr = nil;
  BOOL ok = [handler performRequests:@[req] error:&vnErr];
  CGImageRelease(cropped);

  if (!ok) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"Vision OCR error: %@",
                                           vnErr.localizedDescription ?: @"unknown"];
    }
    return nil;
  }

  NSMutableArray<WXTextItem *> *items = [NSMutableArray array];
  for (VNRecognizedTextObservation *obs in req.results) {
    VNRecognizedText *top = [obs topCandidates:1].firstObject;
    NSString *txt = [top.string
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (!txt.length) continue;

    CGRect bb = obs.boundingBox;
    double screenX = winRect.origin.x + clampedPts.origin.x + bb.origin.x * clampedPts.size.width;
    double screenY = winRect.origin.y + clampedPts.origin.y +
                     (1.0 - (bb.origin.y + bb.size.height)) * clampedPts.size.height;
    double itemW = bb.size.width * clampedPts.size.width;
    double itemH = bb.size.height * clampedPts.size.height;

    WXTextItem *item = [[WXTextItem alloc] init];
    item.text = txt;
    item.rect = CGRectMake(screenX, screenY, itemW, itemH);
    [items addObject:item];
  }

  if (items.count == 0) {
    NSString *label = regionLabel.length ? regionLabel : @"window";
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"Vision OCR returned empty %@ text", label];
    }
    return nil;
  }

  [items sortUsingComparator:^NSComparisonResult(WXTextItem *a, WXTextItem *b) {
    if (fabs(a.rect.origin.y - b.rect.origin.y) > 6.0) {
      return (a.rect.origin.y < b.rect.origin.y) ? NSOrderedAscending : NSOrderedDescending;
    }
    if (a.rect.origin.x < b.rect.origin.x) return NSOrderedAscending;
    if (a.rect.origin.x > b.rect.origin.x) return NSOrderedDescending;
    return NSOrderedSame;
  }];
  return items;
}

static NSString *ocrHeaderTitle(int wid, CGRect winRect, CGRect headerBoxPts,
                                NSString **errOut) {
  NSArray<WXTextItem *> *items =
      recognizeTextItemsInRegion(wid, winRect, headerBoxPts, @"header", errOut);
  if (items.count == 0) return nil;
  NSMutableArray<NSString *> *lines = [NSMutableArray arrayWithCapacity:items.count];
  for (WXTextItem *item in items) {
    [lines addObject:item.text];
  }
  return [lines componentsJoinedByString:@"\n"];
}

static NSString *resolveHeaderTitle(NSString *verifyMode, pid_t pid, int wid, CGRect winRect,
                                    CGRect headerBox, NSString **methodUsedOut,
                                    NSString **errOut) {
  if ([verifyMode isEqualToString:@"ocr"]) {
    NSString *ocrErr = nil;
    NSString *obs = ocrHeaderTitle(wid, winRect, headerBox, &ocrErr);
    if (methodUsedOut) *methodUsedOut = @"ocr";
    if (!obs.length && errOut) *errOut = ocrErr ?: @"OCR failed";
    return obs.length ? obs : nil;
  }

  if ([verifyMode isEqualToString:@"ax"]) {
    NSString *axErr = nil;
    NSString *obs = axHeaderTitleWithContext(pid, winRect, headerBox, &axErr);
    if (methodUsedOut) *methodUsedOut = @"ax";
    if (!obs.length && errOut) *errOut = axErr ?: @"AX header lookup failed";
    return obs.length ? obs : nil;
  }

  // auto (or fallback for header/verify when off): try OCR first, then AX on capture/blank/empty OCR.
  NSString *ocrErr = nil;
  NSString *ocrObs = ocrHeaderTitle(wid, winRect, headerBox, &ocrErr);
  if (ocrObs.length) {
    if (methodUsedOut) *methodUsedOut = @"ocr";
    return ocrObs;
  }

  NSString *axErr = nil;
  NSString *axObs = axHeaderTitleWithContext(pid, winRect, headerBox, &axErr);
  if (axObs.length) {
    if (methodUsedOut) *methodUsedOut = @"ax";
    return axObs;
  }

  if (methodUsedOut) *methodUsedOut = @"ocr";
  if (errOut) {
    *errOut = [NSString stringWithFormat:@"%@; AX fallback failed: %@",
                                         ocrErr ?: @"OCR failed",
                                         axErr ?: @"unavailable"];
  }
  return nil;
}

// ---------- Open chat (AX + Vision OCR Sidebar + Search) ----------

static CGRect resolveSidebarBox(CGRect winRect, CGRect headerBox) {
  double dx = envDouble("WS_SIDEBAR_DX", 56.0);
  double dy = envDouble("WS_SIDEBAR_DY", 56.0);
  double rawW = envDouble("WS_SIDEBAR_W", 0.0);
  double rawH = envDouble("WS_SIDEBAR_H", 0.0);
  double availW = headerBox.origin.x - dx;
  double w = (rawW > 0.0) ? rawW : ((availW > 0.0) ? availW : 254.0);
  double h = (rawH > 0.0) ? rawH : fmax(120.0, winRect.size.height - dy);
  return CGRectMake(dx, dy, w, h);
}

static NSString *stripSidebarTimestampSuffix(NSString *s) {
  if (!s.length) return @"";
  NSRegularExpression *tsSuffix = [NSRegularExpression
      regularExpressionWithPattern:
          @"(?:(?:\\s*(?:(?<!\\d)\\d{1,2}:\\d{2}|(?<!\\d)\\d{4}[/-]\\d{1,2}[/-]\\d{1,2}|(?<!\\d)\\d{1,2}[/-]\\d{1,2}|(?<!\\d)\\d{1,2}月\\d{1,2}日|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]))|(?:\\s+\\b(?:Yesterday|Today|Mon|Tue|Wed|Thu|Fri|Sat|Sun)\\b))+\\s*$"
                           options:NSRegularExpressionCaseInsensitive
                             error:nil];
  NSString *stripped = [tsSuffix
      stringByReplacingMatchesInString:s
                               options:0
                                 range:NSMakeRange(0, s.length)
                          withTemplate:@""];
  return [stripped
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

static void addUniqueOCRMatch(NSMutableArray<WXTextItem *> *bucket, WXTextItem *candidate) {
  CGPoint candMid = CGPointMake(CGRectGetMidX(candidate.rect), CGRectGetMidY(candidate.rect));
  for (WXTextItem *existing in bucket) {
    if (CGRectIntersectsRect(existing.rect, candidate.rect)) {
      return;
    }
    CGPoint exMid = CGPointMake(CGRectGetMidX(existing.rect), CGRectGetMidY(existing.rect));
    if (fabs(exMid.y - candMid.y) < 12.0 && fabs(exMid.x - candMid.x) < 40.0) {
      return;
    }
  }
  [bucket addObject:candidate];
}

typedef NS_ENUM(NSInteger, WXOCROpenStatus) {
  WXOCROpenMatched = 0,
  WXOCROpenCaptureFailed = 1,
  WXOCROpenNoMatch = 2,
  WXOCROpenAmbiguous = 3,
};

static WXOCROpenStatus performOCRSidebarOpen(int wid, CGRect winRect, CGRect sidebarBox,
                                             CGRect headerBox, NSString *targetName,
                                             int jitterPct, NSString **errOut) {
  NSString *trimmedTarget = [targetName
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
  NSString *normTarget = normalizeTitle(trimmedTarget);
  if (!normTarget.length) {
    if (errOut) *errOut = @"empty normalized target name";
    return WXOCROpenNoMatch;
  }

  NSString *ocrErr = nil;
  NSArray<WXTextItem *> *items =
      recognizeTextItemsInRegion(wid, winRect, sidebarBox, @"sidebar", &ocrErr);
  if (!items) {
    if (errOut) *errOut = ocrErr ?: @"sidebar OCR failed";
    return WXOCROpenCaptureFailed;
  }

  NSMutableArray<WXTextItem *> *exactMatches = [NSMutableArray array];
  NSMutableArray<WXTextItem *> *normMatches = [NSMutableArray array];
  NSMutableArray<WXTextItem *> *strippedMatches = [NSMutableArray array];
  for (WXTextItem *item in items) {
    if ([item.text isEqualToString:trimmedTarget]) {
      addUniqueOCRMatch(exactMatches, item);
    }
    NSString *nt = normalizeTitle(item.text);
    if (nt.length && [nt isEqualToString:normTarget]) {
      addUniqueOCRMatch(normMatches, item);
    }
    NSString *st = normalizeTitle(stripSidebarTimestampSuffix(item.text));
    if (st.length && [st isEqualToString:normTarget]) {
      addUniqueOCRMatch(strippedMatches, item);
    }
  }

  WXTextItem *chosen = nil;
  if (exactMatches.count == 1) {
    chosen = exactMatches[0];
  } else if (exactMatches.count > 1) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"ambiguous OCR exact matches (%lu) for %@",
                                           (unsigned long)exactMatches.count, trimmedTarget];
    }
    return WXOCROpenAmbiguous;
  } else if (normMatches.count == 1) {
    chosen = normMatches[0];
  } else if (normMatches.count > 1) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"ambiguous OCR normalized matches (%lu) for %@",
                                           (unsigned long)normMatches.count, trimmedTarget];
    }
    return WXOCROpenAmbiguous;
  } else if (strippedMatches.count == 1) {
    chosen = strippedMatches[0];
  } else if (strippedMatches.count > 1) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"ambiguous OCR timestamp-stripped matches (%lu) for %@",
                                           (unsigned long)strippedMatches.count, trimmedTarget];
    }
    return WXOCROpenAmbiguous;
  } else {
    if (errOut) *errOut = [NSString stringWithFormat:@"no OCR sidebar match for %@", trimmedTarget];
    return WXOCROpenNoMatch;
  }

  if (chosen.rect.size.width <= 0.0 || chosen.rect.size.height <= 0.0) {
    if (errOut) *errOut = @"matched OCR sidebar text has empty bounds";
    return WXOCROpenNoMatch;
  }
  CGPoint mid = CGPointMake(CGRectGetMidX(chosen.rect), CGRectGetMidY(chosen.rect));
  if (!CGRectContainsPoint(winRect, mid)) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"matched OCR sidebar text is outside window for %@",
                                           trimmedTarget];
    }
    return WXOCROpenNoMatch;
  }
  if (envDouble("WS_SIDEBAR_W", 0.0) <= 0.0 && headerBox.origin.x > sidebarBox.origin.x &&
      mid.x >= winRect.origin.x + headerBox.origin.x) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"matched OCR sidebar text crosses header divider for %@",
                                           trimmedTarget];
    }
    return WXOCROpenNoMatch;
  }

  clickAtJitter(mid.x, mid.y, 2.0, jitterPct);
  sleepJitter(450000, jitterPct);
  return WXOCROpenMatched;
}

static void performSearchOpen(NSString *name, CGRect r, double searchDX, double searchDY,
                              int useCmdF, int jitterPct) {
  if (useCmdF) {
    postKeyCode(3, kCGEventFlagMaskCommand, jitterPct); /* Cmd+F */
    sleepJitter(250000, jitterPct);
  } else {
    clickAtJitter(r.origin.x + searchDX, r.origin.y + searchDY, 2.0, jitterPct);
    sleepJitter(300000, jitterPct);
  }
  postKeyCode(0, kCGEventFlagMaskCommand, jitterPct); /* Cmd+A */
  sleepJitter(50000, jitterPct);
  postKeyCode(51, 0, jitterPct); /* Delete */
  sleepJitter(80000, jitterPct);
  pasteText(name, jitterPct);
  sleepJitter(450000, jitterPct);
  postKeyCode(36, 0, jitterPct); /* Return opens top result */
  sleepJitter(700000, jitterPct);
}

typedef NS_ENUM(NSInteger, WXAXOpenStatus) {
  WXAXOpenMatched = 0,
  WXAXOpenNoRows = 1,
  WXAXOpenNoMatch = 2,
  WXAXOpenAmbiguous = 3,
  WXAXOpenVerifyFailed = 4,
};

static WXAXOpenStatus performAXOpen(pid_t pid, CGRect winRect, CGRect headerBox,
                                    NSString *targetName, int jitterPct, NSString **errOut) {
  WXAXSnapshot *snap = collectAXSnapshot(pid);
  if (!snap || snap.sessions.count == 0) {
    if (errOut) *errOut = @"no session_item_ rows in AX tree";
    return WXAXOpenNoRows;
  }

  NSString *trimmedTarget = [targetName
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
  NSString *normTarget = normalizeTitle(trimmedTarget);
  if (!normTarget.length) {
    if (errOut) *errOut = @"empty normalized target name";
    return WXAXOpenNoMatch;
  }

  NSMutableArray<WXSessionRow *> *exactMatches = [NSMutableArray array];
  NSMutableArray<WXSessionRow *> *normMatches = [NSMutableArray array];
  for (WXSessionRow *row in snap.sessions) {
    BOOL exact = (row.idSuffix.length && [row.idSuffix isEqualToString:trimmedTarget]) ||
                 (row.firstLine.length && [row.firstLine isEqualToString:trimmedTarget]);
    if (exact) {
      [exactMatches addObject:row];
    }
    NSString *ns = normalizeTitle(row.idSuffix);
    NSString *nf = normalizeTitle(row.firstLine);
    BOOL norm = (ns.length && [ns isEqualToString:normTarget]) ||
                (nf.length && [nf isEqualToString:normTarget]);
    if (norm) {
      [normMatches addObject:row];
    }
  }

  WXSessionRow *chosen = nil;
  if (exactMatches.count == 1) {
    chosen = exactMatches[0];
  } else if (exactMatches.count > 1) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"ambiguous AX exact matches (%lu) for %@",
                                           (unsigned long)exactMatches.count, trimmedTarget];
    }
    return WXAXOpenAmbiguous;
  } else if (normMatches.count == 1) {
    chosen = normMatches[0];
  } else if (normMatches.count > 1) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"ambiguous AX normalized matches (%lu) for %@",
                                           (unsigned long)normMatches.count, trimmedTarget];
    }
    return WXAXOpenAmbiguous;
  } else {
    if (errOut) *errOut = [NSString stringWithFormat:@"no AX sidebar match for %@", trimmedTarget];
    return WXAXOpenNoMatch;
  }

  if (chosen.rect.size.width <= 0.0 || chosen.rect.size.height <= 0.0) {
    if (errOut) *errOut = @"matched AX sidebar row has empty bounds";
    return WXAXOpenNoMatch;
  }
  CGPoint mid = CGPointMake(CGRectGetMidX(chosen.rect), CGRectGetMidY(chosen.rect));
  if (!CGRectContainsPoint(winRect, mid)) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"matched AX sidebar row is off-screen for %@",
                                           trimmedTarget];
    }
    return WXAXOpenNoMatch;
  }

  BOOL alreadyActive = chosen.selected &&
                       waitForChatSelection(pid, winRect, headerBox, trimmedTarget, 1, 0);
  if (!alreadyActive) {
    clickAtJitter(mid.x, mid.y, 3.0, jitterPct);
    sleepJitter(350000, jitterPct);
    if (!waitForChatSelection(pid, winRect, headerBox, trimmedTarget, 8, 150000)) {
      if (errOut) {
        *errOut = @"AX chat selection did not verify chat_message_list and selected state";
      }
      return WXAXOpenVerifyFailed;
    }
  }

  return WXAXOpenMatched;
}

// ---------- Attachment validation & staging ----------

static BOOL validateAttachmentPaths(NSArray<NSString *> *paths, NSString **errOut) {
  if (paths.count == 0) {
    if (errOut) *errOut = @"at least one attachment path is required";
    return NO;
  }
  if (paths.count > kMaxAttachments) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"too many attachments (%lu > %lu)",
                                           (unsigned long)paths.count,
                                           (unsigned long)kMaxAttachments];
    }
    return NO;
  }

  unsigned long long totalBytes = 0;
  for (id obj in paths) {
    if (![obj isKindOfClass:[NSString class]]) {
      if (errOut) *errOut = @"attachment paths must be strings";
      return NO;
    }
    NSString *p = (NSString *)obj;
    if (!p.length) {
      if (errOut) *errOut = @"empty attachment path rejected";
      return NO;
    }
    struct stat st;
    if (lstat(p.fileSystemRepresentation, &st) != 0) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"attachment missing or inaccessible (%@): %s",
                                             p, strerror(errno)];
      }
      return NO;
    }
    if (S_ISLNK(st.st_mode)) {
      if (errOut) *errOut = [NSString stringWithFormat:@"symlink attachment rejected: %@", p];
      return NO;
    }
    if (S_ISDIR(st.st_mode)) {
      if (errOut) *errOut = [NSString stringWithFormat:@"directory attachment rejected: %@", p];
      return NO;
    }
    if (!S_ISREG(st.st_mode)) {
      if (errOut) *errOut = [NSString stringWithFormat:@"non-regular attachment rejected: %@", p];
      return NO;
    }
    if (st.st_size <= 0) {
      if (errOut) *errOut = [NSString stringWithFormat:@"empty file attachment rejected: %@", p];
      return NO;
    }
    unsigned long long sz = (unsigned long long)st.st_size;
    if (sz > kMaxAttachmentsBytes || totalBytes > kMaxAttachmentsBytes - sz) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"attachments exceed 100 MiB total limit (%llu bytes)",
                                             kMaxAttachmentsBytes];
      }
      return NO;
    }
    totalBytes += sz;
  }
  return YES;
}

static NSString *sanitizeStageBasename(NSString *rawPath, NSUInteger index,
                                       NSMutableSet<NSString *> *usedNames) {
  NSString *base = rawPath.lastPathComponent;
  if (!base.length || [base isEqualToString:@"."] || [base isEqualToString:@".."]) {
    base = [NSString stringWithFormat:@"attachment_%lu", (unsigned long)index];
  }
  if ([base hasPrefix:@"."]) {
    base = [@"f_" stringByAppendingString:base];
  }
  NSString *candidate = base;
  NSUInteger counter = 2;
  while ([usedNames containsObject:candidate]) {
    candidate = [NSString stringWithFormat:@"%lu_%@", (unsigned long)counter, base];
    counter += 1;
  }
  [usedNames addObject:candidate];
  return candidate;
}

static NSString *stageAttachmentsToTempDir(NSArray<NSString *> *paths, NSString **errOut) {
  if (paths.count == 0 || paths.count > kMaxAttachments) {
    if (errOut) *errOut = @"attachment count out of range during staging";
    return nil;
  }
  NSString *tmpl = [NSTemporaryDirectory() stringByAppendingPathComponent:@"wxsend-stage-XXXXXX"];
  char *buf = strdup(tmpl.fileSystemRepresentation);
  if (!buf) {
    if (errOut) *errOut = @"failed to allocate staging directory buffer";
    return nil;
  }
  if (!mkdtemp(buf)) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"mkdtemp failed: %s", strerror(errno)];
    }
    free(buf);
    return nil;
  }
  if (chmod(buf, 0700) != 0) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"chmod on staging directory failed: %s",
                                           strerror(errno)];
    }
    (void)rmdir(buf);
    free(buf);
    return nil;
  }
  NSFileManager *fm = [NSFileManager defaultManager];
  NSString *stageDir = [fm stringWithFileSystemRepresentation:buf length:strlen(buf)];
  if (!stageDir) {
    if (errOut) *errOut = @"failed to build staging directory path";
    (void)rmdir(buf);
    free(buf);
    return nil;
  }
  free(buf);

  NSMutableSet<NSString *> *usedNames = [NSMutableSet set];
  unsigned long long totalBytes = 0;
  NSUInteger idx = 1;

  for (NSString *srcPath in paths) {
    NSString *dstName = sanitizeStageBasename(srcPath, idx, usedNames);
    NSString *dstPath = [stageDir stringByAppendingPathComponent:dstName];

    int srcFd = open(srcPath.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (srcFd < 0) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"failed to open attachment %@: %s",
                                             srcPath, strerror(errno)];
      }
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }

    struct stat st;
    if (fstat(srcFd, &st) != 0) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"fstat failed on attachment %@: %s",
                                             srcPath, strerror(errno)];
      }
      close(srcFd);
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }
    if (!S_ISREG(st.st_mode)) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"non-regular attachment rejected during stage: %@",
                                             srcPath];
      }
      close(srcFd);
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }
    if (st.st_size <= 0) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"empty attachment rejected during stage: %@",
                                             srcPath];
      }
      close(srcFd);
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }
    unsigned long long declaredSz = (unsigned long long)st.st_size;
    if (declaredSz > kMaxAttachmentsBytes || totalBytes > kMaxAttachmentsBytes - declaredSz) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"attachments exceed 100 MiB total limit (%llu bytes)",
                                             kMaxAttachmentsBytes];
      }
      close(srcFd);
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }

    int dstFd = open(dstPath.fileSystemRepresentation,
                     O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (dstFd < 0) {
      if (errOut) {
        *errOut = [NSString stringWithFormat:@"failed to create staged file %@: %s",
                                             dstPath, strerror(errno)];
      }
      close(srcFd);
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }
    (void)fchmod(dstFd, 0600);

    uint8_t copyBuf[65536];
    unsigned long long copiedThisFile = 0;
    BOOL copyFailed = NO;
    for (;;) {
      ssize_t nread = read(srcFd, copyBuf, sizeof(copyBuf));
      if (nread == 0) break;
      if (nread < 0) {
        if (errno == EINTR) continue;
        if (errOut) {
          *errOut = [NSString stringWithFormat:@"read failed staging %@: %s",
                                               srcPath, strerror(errno)];
        }
        copyFailed = YES;
        break;
      }
      if ((unsigned long long)nread > kMaxAttachmentsBytes - totalBytes) {
        if (errOut) {
          *errOut = [NSString stringWithFormat:@"attachments exceed 100 MiB total limit (%llu bytes)",
                                               kMaxAttachmentsBytes];
        }
        copyFailed = YES;
        break;
      }
      ssize_t off = 0;
      while (off < nread) {
        ssize_t nwritten = write(dstFd, copyBuf + off, (size_t)(nread - off));
        if (nwritten < 0) {
          if (errno == EINTR) continue;
          if (errOut) {
            *errOut = [NSString stringWithFormat:@"write failed staging %@: %s",
                                                 dstPath, strerror(errno)];
          }
          copyFailed = YES;
          break;
        }
        off += nwritten;
      }
      if (copyFailed) break;
      copiedThisFile += (unsigned long long)nread;
      totalBytes += (unsigned long long)nread;
    }

    close(dstFd);
    close(srcFd);
    if (copyFailed || copiedThisFile == 0) {
      if (!copyFailed && errOut) {
        *errOut = [NSString stringWithFormat:@"empty file read while staging %@", srcPath];
      }
      [fm removeItemAtPath:stageDir error:nil];
      return nil;
    }
    idx += 1;
  }
  return stageDir;
}

static void focusInputArea(pid_t pid, CGRect r, double inputDX, double inputDYB, int jitterPct) {
  CGPoint axPt = CGPointZero;
  if (findInputTextAreaPoint(pid, r, &axPt)) {
    clickAtJitter(axPt.x, axPt.y, 3.0, jitterPct);
  } else {
    clickAtJitter(r.origin.x + inputDX, r.origin.y + r.size.height - inputDYB, 3.0, jitterPct);
  }
  sleepJitter(250000, jitterPct);
}

static void submitMessage(CGRect r, NSString *submitMode, double sendDXR, double sendDYB,
                          int jitterPct) {
  if ([submitMode isEqualToString:@"click"]) {
    clickAtJitter(r.origin.x + r.size.width - sendDXR, r.origin.y + r.size.height - sendDYB,
                  2.0, jitterPct);
  } else {
    postKeyCode(36, 0, jitterPct); /* Return */
  }
  sleepJitter(300000, jitterPct);
}

static BOOL waitForOpenPanel(pid_t pid, int maxAttempts, useconds_t sleepUs, CGRect *listRectOut) {
  for (int i = 0; i < maxAttempts; i++) {
    WXAXSnapshot *snap = collectAXSnapshot(pid);
    if (snap && (snap.hasOpenPanel || snap.openPanelLists.count > 0)) {
      if (listRectOut && snap.openPanelLists.count > 0) {
        CGRect best = CGRectZero;
        double bestArea = 0.0;
        for (NSValue *v in snap.openPanelLists) {
          CGRect lr = [v rectValue];
          double area = lr.size.width * lr.size.height;
          if (area > bestArea) {
            bestArea = area;
            best = lr;
          }
        }
        *listRectOut = best;
      }
      return YES;
    }
    if (i + 1 < maxAttempts) usleep(sleepUs);
  }
  return NO;
}

static BOOL isOpenPanelOpen(pid_t pid) {
  WXAXSnapshot *snap = collectAXSnapshot(pid);
  return snap && (snap.hasOpenPanel || snap.openPanelLists.count > 0);
}

static BOOL waitForOpenPanelClosed(pid_t pid, int maxAttempts, useconds_t sleepUs) {
  for (int i = 0; i < maxAttempts; i++) {
    if (!isOpenPanelOpen(pid)) {
      return YES;
    }
    if (i + 1 < maxAttempts) usleep(sleepUs);
  }
  return NO;
}

static void dismissOpenPanelIfPresent(pid_t pid, int jitterPct) {
  for (int i = 0; i < 2; i++) {
    if (!isOpenPanelOpen(pid)) break;
    postKeyCode(53, 0, jitterPct); /* Escape */
    sleepJitter(180000, jitterPct);
  }
}

static BOOL sendStagedAttachments(pid_t pid, CGRect r, NSArray<NSString *> *attachments,
                                  BOOL draftOnly, NSString *attachMode, NSString *submitMode,
                                  double sendDXR, double sendDYB, int jitterPct,
                                  NSString **errOut) {
  NSString *stageErr = nil;
  NSString *stageDir = stageAttachmentsToTempDir(attachments, &stageErr);
  if (!stageDir) {
    if (errOut) *errOut = stageErr ?: @"failed to stage attachments";
    return NO;
  }

  BOOL success = NO;
  @try {
    const char *rawAttachDX = getenv("WS_ATTACH_DX");
    const char *rawAttachDYB = getenv("WS_ATTACH_DYB");
    BOOL hasExplicitCoords = (rawAttachDX && *rawAttachDX) || (rawAttachDYB && *rawAttachDYB);
    double attachDX = envDouble("WS_ATTACH_DX", 355.0);
    double attachDYB = envDouble("WS_ATTACH_DYB", 170.0);

    BOOL useClickOnly = [attachMode isEqualToString:@"click"] ||
                        ([attachMode isEqualToString:@"auto"] && hasExplicitCoords);

    BOOL openPanelReady = NO;
    if (useClickOnly) {
      hoverAndClickJitter(r.origin.x + attachDX, r.origin.y + r.size.height - attachDYB,
                          2.0, jitterPct);
      openPanelReady = waitForOpenPanel(pid, 6, 150000, NULL);
    } else {
      postKeyCode(31, kCGEventFlagMaskCommand, jitterPct); /* Cmd+O */
      openPanelReady = waitForOpenPanel(pid, 6, 150000, NULL);
      if (!openPanelReady && [attachMode isEqualToString:@"auto"]) {
        hoverAndClickJitter(r.origin.x + attachDX, r.origin.y + r.size.height - attachDYB,
                            2.0, jitterPct);
        openPanelReady = waitForOpenPanel(pid, 6, 150000, NULL);
      }
    }

    if (!openPanelReady) {
      if (errOut) {
        *errOut = @"attachment picker Open panel did not appear; aborting without typing";
      }
      return NO;
    }

    // Open Go to Folder inside file picker (Cmd+Shift+G) and navigate to isolated temp dir.
    postKeyCode(5, kCGEventFlagMaskCommand | kCGEventFlagMaskShift, jitterPct);
    sleepJitter(400000, jitterPct);
    postKeyCode(0, kCGEventFlagMaskCommand, jitterPct); /* Cmd+A */
    sleepJitter(60000, jitterPct);
    pasteText(stageDir, jitterPct);
    sleepJitter(250000, jitterPct);
    postKeyCode(36, 0, jitterPct); /* Return navigates Open panel to stageDir */
    sleepJitter(550000, jitterPct);

    // Focus verified file list in Open panel; fail closed if absent.
    CGRect listRect = CGRectZero;
    BOOL hasList = waitForOpenPanel(pid, 8, 120000, &listRect) && !CGRectIsEmpty(listRect);
    if (!hasList) {
      dismissOpenPanelIfPresent(pid, jitterPct);
      if (errOut) {
        *errOut = @"Open panel file list did not appear in AX tree; aborting attachment selection";
      }
      return NO;
    }

    clickAtJitter(CGRectGetMidX(listRect), CGRectGetMidY(listRect), 3.0, jitterPct);
    sleepJitter(180000, jitterPct);
    postKeyCode(0, kCGEventFlagMaskCommand, jitterPct); /* Cmd+A */
    sleepJitter(180000, jitterPct);
    postKeyCode(36, 0, jitterPct); /* Return confirms NSOpenPanel (never click Open button) */
    sleepJitter(700000, jitterPct);

    if (!waitForOpenPanelClosed(pid, 8, 120000)) {
      dismissOpenPanelIfPresent(pid, jitterPct);
      if (errOut) {
        *errOut = @"Open panel remained open after confirming selection; aborting before submit";
      }
      return NO;
    }

    if (!draftOnly) {
      submitMessage(r, submitMode, sendDXR, sendDYB, jitterPct);
    }
    success = YES;
  } @finally {
    [[NSFileManager defaultManager] removeItemAtPath:stageDir error:nil];
  }
  return success;
}

// ---------- Mutating command runner (always under GUI lock) ----------

@interface WXMutatingRequest : NSObject
@property(nonatomic, assign) BOOL isOpen;
@property(nonatomic, assign) BOOL isSend;
@property(nonatomic, assign) BOOL isStage;
@property(nonatomic, assign) BOOL isSendFile;
@property(nonatomic, assign) BOOL jsonMode;
@property(nonatomic, copy) NSString *arg2;
@property(nonatomic, copy) NSArray<NSString *> *sendFilePaths;
@property(nonatomic, copy) NSString *jsonTarget;
@property(nonatomic, copy) NSString *jsonName;
@property(nonatomic, copy) NSString *jsonBody;
@property(nonatomic, copy) NSArray<NSString *> *jsonAttachments;
@property(nonatomic, assign) BOOL draftOnly;
@property(nonatomic, copy) NSString *verifyMode;
@property(nonatomic, copy) NSString *openMode;
@property(nonatomic, copy) NSString *submitMode;
@property(nonatomic, copy) NSString *attachMode;
@property(nonatomic, assign) CGRect headerBox;
@end

@implementation WXMutatingRequest
@end

static int runMutatingCommand(WXMutatingRequest *req) {
  CGRect r;
  pid_t pid = 0;
  int wid = 0;
  if (!findWeChat(&r, &pid, &wid)) {
    return failCommand(req.jsonMode, 3, req.jsonTarget, @"no WeChat window");
  }

  // Safety: refuse to act on a minimized/tiny window (offsets would misfire).
  if (r.size.width < 900 || r.size.height < 600) {
    NSString *msg = [NSString
        stringWithFormat:@"WeChat window too small (%.0fx%.0f); resize it to a normal window first",
                         r.size.width, r.size.height];
    return failCommand(req.jsonMode, 4, req.jsonTarget, msg);
  }

  double minIdleSec = envDouble("WS_MIN_IDLE_SEC", 2.0);
  if (minIdleSec > 0.0) {
    double idleSec = CGEventSourceSecondsSinceLastEventType(
        kCGEventSourceStateHIDSystemState, kCGAnyInputEventType);
    if (idleSec < minIdleSec) {
      NSString *msg = [NSString
          stringWithFormat:@"user is actively using keyboard/mouse (idle=%.2fs < %.2fs); aborting",
                           idleSec, minIdleSec];
      return failCommand(req.jsonMode, 7, req.jsonTarget, msg);
    }
  }

  int jitterPct = envInt("WS_JITTER_PCT", 30);
  if (jitterPct < 0) jitterPct = 0;
  if (jitterPct > 60) jitterPct = 60;
  int useCmdF = envInt("WS_USE_CMDF", 1);

  int clickTitlebar = envInt("WS_CLICK_TITLEBAR", 1);
  double titlebarDX = envDouble("WS_TITLEBAR_DX", 310.0);
  double titlebarDY = envDouble("WS_TITLEBAR_DY", 18.0);

  // relative offsets (points), tunable via env
  double searchDX = envDouble("WS_SEARCH_DX", 163.0);
  double searchDY = envDouble("WS_SEARCH_DY", 22.0);
  double inputDX  = envDouble("WS_INPUT_DX", 565.0);
  double inputDYB = envDouble("WS_INPUT_DYB", 139.0);
  double sendDXR  = envDouble("WS_SEND_DXR", 50.0);
  double sendDYB  = envDouble("WS_SEND_DYB", 34.0);

  if (!AXIsProcessTrusted()) {
    return failCommand(req.jsonMode, 5, req.jsonTarget, @"Accessibility permission required");
  }

  activateApp(pid);
  sleepJitter(500000, jitterPct);
  NSRunningApplication *front = [[NSWorkspace sharedWorkspace] frontmostApplication];
  if (!front || front.processIdentifier != pid) {
    return failCommand(req.jsonMode, 5, req.jsonTarget,
                       @"WeChat is not frontmost after activate; aborting");
  }

  if (clickTitlebar != 0) {
    clickAtJitter(r.origin.x + titlebarDX, r.origin.y + titlebarDY, 2.0, jitterPct);
    sleepJitter(150000, jitterPct);
  }

  if (req.isSend) {
    focusInputArea(pid, r, inputDX, inputDYB, jitterPct);
    pasteText(req.arg2, jitterPct);
    sleepJitter(350000, jitterPct);
    if (!req.draftOnly) {
      submitMessage(r, req.submitMode, sendDXR, sendDYB, jitterPct);
      printf("sent %s\n", req.arg2.UTF8String);
    } else {
      printf("staged %s\n", req.arg2.UTF8String);
    }
    return 0;
  }

  if (req.isStage) {
    focusInputArea(pid, r, inputDX, inputDYB, jitterPct);
    pasteText(req.arg2, jitterPct);
    sleepJitter(350000, jitterPct);
    printf("staged %s\n", req.arg2.UTF8String);
    return 0;
  }

  if (req.isSendFile) {
    focusInputArea(pid, r, inputDX, inputDYB, jitterPct);
    NSString *attachErr = nil;
    if (!sendStagedAttachments(pid, r, req.sendFilePaths, req.draftOnly, req.attachMode,
                               req.submitMode, sendDXR, sendDYB, jitterPct, &attachErr)) {
      fprintf(stderr, "%s\n", (attachErr ?: @"failed to send attachments").UTF8String);
      return 6;
    }
    printf("%s %s\n", req.draftOnly ? "staged-file" : "sent-file",
           req.sendFilePaths.firstObject.UTF8String);
    return 0;
  }

  // open or json
  NSString *targetDisplayName = req.isOpen ? req.arg2 : req.jsonName;
  CGRect sidebarBox = resolveSidebarBox(r, req.headerBox);
  BOOL usedSearchOpen = NO;
  BOOL needOpenNav = ![req.openMode isEqualToString:@"current"];

  if (needOpenNav && ![req.verifyMode isEqualToString:@"off"] &&
      ([req.openMode isEqualToString:@"auto"] || [req.openMode isEqualToString:@"ocr"])) {
    NSString *preMethod = nil;
    NSString *preHdr = resolveHeaderTitle(req.verifyMode, pid, wid, r, req.headerBox,
                                          &preMethod, NULL);
    if (preHdr.length && headerMatches(preHdr, targetDisplayName)) {
      needOpenNav = NO;
    }
  }

  if (needOpenNav) {
    if ([req.openMode isEqualToString:@"search"]) {
      performSearchOpen(targetDisplayName, r, searchDX, searchDY, useCmdF, jitterPct);
      usedSearchOpen = YES;
    } else if ([req.openMode isEqualToString:@"ocr"]) {
      NSString *ocrOpenErr = nil;
      WXOCROpenStatus ocrStatus = performOCRSidebarOpen(
          wid, r, sidebarBox, req.headerBox, targetDisplayName, jitterPct, &ocrOpenErr);
      if (ocrStatus != WXOCROpenMatched) {
        return failCommand(req.jsonMode, 6, req.jsonTarget,
                           ocrOpenErr ?: @"OCR sidebar chat not found");
      }
    } else {
      // ax or auto
      NSString *axOpenErr = nil;
      WXAXOpenStatus axStatus =
          performAXOpen(pid, r, req.headerBox, targetDisplayName, jitterPct, &axOpenErr);
      if (axStatus == WXAXOpenMatched) {
        usedSearchOpen = NO;
      } else if (axStatus == WXAXOpenAmbiguous || axStatus == WXAXOpenVerifyFailed) {
        return failCommand(req.jsonMode, 6, req.jsonTarget,
                           axOpenErr ?: @"AX chat selection failed");
      } else if ([req.openMode isEqualToString:@"ax"]) {
        return failCommand(req.jsonMode, 6, req.jsonTarget,
                           axOpenErr ?: @"AX chat not found");
      } else if ([req.verifyMode isEqualToString:@"off"]) {
        // Never click OCR sidebar candidates without post-open header verification.
        performSearchOpen(targetDisplayName, r, searchDX, searchDY, useCmdF, jitterPct);
        usedSearchOpen = YES;
      } else {
        // auto: AX had no rows/match -> try Vision OCR sidebar before search fallback.
        NSString *ocrOpenErr = nil;
        WXOCROpenStatus ocrStatus = performOCRSidebarOpen(
            wid, r, sidebarBox, req.headerBox, targetDisplayName, jitterPct, &ocrOpenErr);
        if (ocrStatus == WXOCROpenMatched) {
          usedSearchOpen = NO;
        } else if (ocrStatus == WXOCROpenAmbiguous) {
          return failCommand(req.jsonMode, 6, req.jsonTarget,
                             ocrOpenErr ?: @"ambiguous OCR sidebar match");
        } else {
          performSearchOpen(targetDisplayName, r, searchDX, searchDY, useCmdF, jitterPct);
          usedSearchOpen = YES;
        }
      }
    }
  }

  NSString *verifyMethod = @"off";
  if (![req.verifyMode isEqualToString:@"off"]) {
    NSString *hdrErr = nil;
    NSString *observed = nil;
    int maxHeaderAttempts = ([req.openMode isEqualToString:@"current"] || !needOpenNav) ? 1 : 3;
    for (int attempt = 0; attempt < maxHeaderAttempts; attempt++) {
      hdrErr = nil;
      observed = resolveHeaderTitle(req.verifyMode, pid, wid, r, req.headerBox,
                                    &verifyMethod, &hdrErr);
      if (observed.length && headerMatches(observed, targetDisplayName)) {
        break;
      }
      if (attempt + 1 < maxHeaderAttempts) {
        usleep(250000);
      }
    }
    if (!observed.length) {
      if (usedSearchOpen) {
        postKeyCode(53, 0, jitterPct); /* Esc clears lingering search overlay */
      }
      return failCommand(req.jsonMode, 6, req.jsonTarget,
                         hdrErr ?: @"header verification failed before typing");
    }
    if (!headerMatches(observed, targetDisplayName)) {
      if (usedSearchOpen) {
        postKeyCode(53, 0, jitterPct);
      }
      NSString *oneLine = [[observed componentsSeparatedByCharactersInSet:
          [NSCharacterSet newlineCharacterSet]] componentsJoinedByString:@" | "];
      return failCommand(
          req.jsonMode, 6, req.jsonTarget,
          [NSString stringWithFormat:@"header mismatch: expected=%@ observed=%@",
                                     targetDisplayName, oneLine]);
    }
  }

  if (req.isOpen) {
    printf("opened %s\n", req.arg2.UTF8String);
    return 0;
  }

  // jsonMode execution
  focusInputArea(pid, r, inputDX, inputDYB, jitterPct);
  if (req.jsonBody.length > 0) {
    pasteText(req.jsonBody, jitterPct);
    sleepJitter(350000, jitterPct);
  }

  if (req.jsonAttachments.count > 0) {
    NSString *attachErr = nil;
    if (!sendStagedAttachments(pid, r, req.jsonAttachments, req.draftOnly, req.attachMode,
                               req.submitMode, sendDXR, sendDYB, jitterPct, &attachErr)) {
      return failJsonAndStderr(6, req.jsonTarget, attachErr ?: @"attachment send failed");
    }
  } else if (!req.draftOnly) {
    submitMessage(r, req.submitMode, sendDXR, sendDYB, jitterPct);
  }

  printJsonResult(@{
    @"state": req.draftOnly ? @"staged" : @"sent",
    @"target": req.jsonTarget ?: @"",
    @"verify_method": verifyMethod,
  });
  return 0;
}

int main(int argc, char **argv) {
  @autoreleasepool {
    if (argc < 2) {
      fprintf(stderr,
              "usage: bounds | chats | header | verify <expected> | open <name> | send <body> | stage <body> | send-file <path...> | json\n");
      return 2;
    }
    NSString *cmd = [NSString stringWithUTF8String:argv[1]];
    if (!cmd) {
      fprintf(stderr, "invalid UTF-8 command\n");
      return 2;
    }

    BOOL isBounds = [cmd isEqualToString:@"bounds"];
    BOOL isChats = [cmd isEqualToString:@"chats"];
    BOOL isHeader = [cmd isEqualToString:@"header"];
    BOOL isVerify = [cmd isEqualToString:@"verify"];
    BOOL isOpen = [cmd isEqualToString:@"open"];
    BOOL isSend = [cmd isEqualToString:@"send"];
    BOOL isStage = [cmd isEqualToString:@"stage"];
    BOOL isSendFile = [cmd isEqualToString:@"send-file"];
    BOOL jsonMode = [cmd isEqualToString:@"json"];

    if (!(isBounds || isChats || isHeader || isVerify || isOpen ||
          isSend || isStage || isSendFile || jsonMode)) {
      fprintf(stderr, "unknown command\n");
      return 2;
    }

    NSString *arg2 = nil;
    if (isVerify || isOpen || isSend || isStage) {
      if (argc < 3) {
        fprintf(stderr, "usage: wxsend %s <%s>\n",
                cmd.UTF8String, (isSend || isStage) ? "body" : "name");
        return 2;
      }
      arg2 = [NSString stringWithUTF8String:argv[2]];
      if (!arg2 || !arg2.length) {
        fprintf(stderr, "invalid or empty argument\n");
        return 2;
      }
    }

    NSMutableArray<NSString *> *sendFilePaths = nil;
    if (isSendFile) {
      if (argc < 3) {
        fprintf(stderr, "usage: wxsend send-file <path> [path2...]\n");
        return 2;
      }
      sendFilePaths = [NSMutableArray array];
      for (int i = 2; i < argc; i++) {
        NSString *p = [NSString stringWithUTF8String:argv[i]];
        if (!p || !p.length) {
          fprintf(stderr, "invalid or empty attachment path\n");
          return 2;
        }
        [sendFilePaths addObject:p];
      }
      NSString *attachValErr = nil;
      if (!validateAttachmentPaths(sendFilePaths, &attachValErr)) {
        fprintf(stderr, "%s\n", (attachValErr ?: @"invalid attachment").UTF8String);
        return 2;
      }
    }

    NSString *jsonTarget = @"";
    NSString *jsonName = nil;
    NSString *jsonBody = @"";
    NSMutableArray<NSString *> *jsonAttachments = [NSMutableArray array];
    BOOL draftOnly = envFlag("WS_DRAFT_ONLY", NO);

    if (jsonMode) {
      NSData *inData = [[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
      if (!inData.length) {
        return failJsonAndStderr(2, @"", @"empty stdin JSON");
      }
      NSError *jsonErr = nil;
      id parsed = [NSJSONSerialization JSONObjectWithData:inData options:0 error:&jsonErr];
      if (![parsed isKindOfClass:[NSDictionary class]]) {
        return failJsonAndStderr(
            2, @"",
            [NSString stringWithFormat:@"invalid JSON: %@",
                                       jsonErr.localizedDescription ?: @"expected object"]);
      }
      NSDictionary *jsonReq = (NSDictionary *)parsed;
      NSCharacterSet *ws = [NSCharacterSet whitespaceAndNewlineCharacterSet];
      if ([jsonReq[@"target"] isKindOfClass:[NSString class]]) {
        jsonTarget = jsonReq[@"target"];
      }
      if ([jsonReq[@"display_name"] isKindOfClass:[NSString class]]) {
        jsonName = [jsonReq[@"display_name"] stringByTrimmingCharactersInSet:ws];
      }
      NSDictionary *meta = [jsonReq[@"metadata"] isKindOfClass:[NSDictionary class]]
          ? jsonReq[@"metadata"]
          : nil;
      if (!jsonName.length && meta && [meta[@"display_name"] isKindOfClass:[NSString class]]) {
        jsonName = [meta[@"display_name"] stringByTrimmingCharactersInSet:ws];
      }
      if (!jsonName.length) {
        jsonName = [jsonTarget stringByTrimmingCharactersInSet:ws];
      }
      if (jsonReq[@"body"] && jsonReq[@"body"] != [NSNull null]) {
        if (![jsonReq[@"body"] isKindOfClass:[NSString class]]) {
          return failJsonAndStderr(2, jsonTarget, @"body must be a string");
        }
        jsonBody = jsonReq[@"body"];
      }

      id rawMode = jsonReq[@"mode"];
      if (rawMode && rawMode != [NSNull null]) {
        if (![rawMode isKindOfClass:[NSString class]]) {
          return failJsonAndStderr(2, jsonTarget, @"mode must be a string (send or stage)");
        }
        NSString *m = [(NSString *)rawMode lowercaseString];
        if ([m isEqualToString:@"stage"]) {
          draftOnly = YES;
        } else if (![m isEqualToString:@"send"]) {
          return failJsonAndStderr(
              2, jsonTarget,
              [NSString stringWithFormat:@"invalid JSON mode: %@ (expected send or stage)", m]);
        }
      }

      id rawDraftOnly = jsonReq[@"draft_only"];
      if (rawDraftOnly && rawDraftOnly != [NSNull null]) {
        if (![rawDraftOnly isKindOfClass:[NSNumber class]]) {
          return failJsonAndStderr(2, jsonTarget, @"draft_only must be a boolean");
        }
        if ([(NSNumber *)rawDraftOnly boolValue]) {
          draftOnly = YES;
        }
      }

      id rawAttachments = jsonReq[@"attachments"];
      if (rawAttachments && rawAttachments != [NSNull null]) {
        if (![rawAttachments isKindOfClass:[NSArray class]]) {
          return failJsonAndStderr(2, jsonTarget, @"attachments must be an array of paths");
        }
        NSArray *arr = (NSArray *)rawAttachments;
        for (id item in arr) {
          if (![item isKindOfClass:[NSString class]]) {
            return failJsonAndStderr(2, jsonTarget, @"each attachment must be a string path");
          }
          [jsonAttachments addObject:(NSString *)item];
        }
        if (jsonAttachments.count > 0) {
          NSString *attachErr = nil;
          if (!validateAttachmentPaths(jsonAttachments, &attachErr)) {
            return failJsonAndStderr(2, jsonTarget, attachErr ?: @"invalid attachment");
          }
        }
      }

      if (!jsonName.length || (!jsonBody.length && jsonAttachments.count == 0)) {
        return failJsonAndStderr(
            2, jsonTarget, @"target/display_name and body (or attachments) are required");
      }
    }

    NSString *verifyMode = [envString("WS_VERIFY_TARGET", @"auto") lowercaseString];
    NSString *openMode = [envString("WS_OPEN_MODE", @"auto") lowercaseString];
    NSString *submitMode = [envString("WS_SUBMIT_MODE", @"return") lowercaseString];
    NSString *attachMode = [envString("WS_ATTACH_MODE", @"auto") lowercaseString];

    if (!([verifyMode isEqualToString:@"auto"] || [verifyMode isEqualToString:@"ocr"] ||
          [verifyMode isEqualToString:@"ax"] || [verifyMode isEqualToString:@"off"])) {
      NSString *msg = [NSString
          stringWithFormat:@"invalid WS_VERIFY_TARGET: %@ (expected auto, ocr, ax, or off)",
                           verifyMode];
      return failCommand(jsonMode, 2, jsonTarget, msg);
    }
    if (!([openMode isEqualToString:@"auto"] || [openMode isEqualToString:@"ax"] ||
          [openMode isEqualToString:@"ocr"] || [openMode isEqualToString:@"search"] ||
          [openMode isEqualToString:@"current"])) {
      NSString *msg = [NSString
          stringWithFormat:@"invalid WS_OPEN_MODE: %@ (expected auto, ax, ocr, search, or current)",
                           openMode];
      return failCommand(jsonMode, 2, jsonTarget, msg);
    }
    if (!([submitMode isEqualToString:@"return"] || [submitMode isEqualToString:@"click"])) {
      NSString *msg = [NSString
          stringWithFormat:@"invalid WS_SUBMIT_MODE: %@ (expected return or click)",
                           submitMode];
      return failCommand(jsonMode, 2, jsonTarget, msg);
    }
    if (!([attachMode isEqualToString:@"auto"] || [attachMode isEqualToString:@"cmdo"] ||
          [attachMode isEqualToString:@"click"])) {
      NSString *msg = [NSString
          stringWithFormat:@"invalid WS_ATTACH_MODE: %@ (expected auto, cmdo, or click)",
                           attachMode];
      return failCommand(jsonMode, 2, jsonTarget, msg);
    }
    if ((isOpen || jsonMode) && [openMode isEqualToString:@"ocr"] &&
        [verifyMode isEqualToString:@"off"]) {
      return failCommand(
          jsonMode, 2, jsonTarget,
          @"WS_OPEN_MODE=ocr requires WS_VERIFY_TARGET != off so sidebar OCR clicks are header-verified");
    }

    CGRect headerBox = CGRectMake(
        envDouble("WS_HEADER_DX", 310.0),
        envDouble("WS_HEADER_DY", 8.0),
        envDouble("WS_HEADER_W", 520.0),
        envDouble("WS_HEADER_H", 56.0));

    // Read-only commands (do not acquire GUI lock)
    if (isBounds || isChats || isHeader || isVerify) {
      CGRect r;
      pid_t pid = 0;
      int wid = 0;
      if (!findWeChat(&r, &pid, &wid)) {
        fprintf(stderr, "no WeChat window\n");
        return 3;
      }

      if (isBounds) {
        printf("pid=%d wid=%d x=%.0f y=%.0f w=%.0f h=%.0f\n",
               pid, wid, r.origin.x, r.origin.y, r.size.width, r.size.height);
        return 0;
      }

      if (isChats) {
        BOOL axTrusted = AXIsProcessTrusted();
        NSMutableArray<NSDictionary *> *chatsOut = [NSMutableArray array];
        NSString *chatsSource = [openMode isEqualToString:@"ocr"] ? @"ocr" : @"ax";
        CGRect sidebarBox = resolveSidebarBox(r, headerBox);

        if (axTrusted && ![openMode isEqualToString:@"ocr"]) {
          WXAXSnapshot *snap = collectAXSnapshot(pid);
          for (WXSessionRow *row in snap.sessions) {
            [chatsOut addObject:@{
              @"name": row.displayName ?: @"",
              @"title": row.rawTitle ?: @"",
              @"selected": @(row.selected),
              @"x": @(row.rect.origin.x),
              @"y": @(row.rect.origin.y),
              @"w": @(row.rect.size.width),
              @"h": @(row.rect.size.height),
            }];
          }
        }

        if (chatsOut.count == 0 && ![openMode isEqualToString:@"ax"]) {
          NSString *ocrErr = nil;
          NSArray<WXTextItem *> *ocrItems =
              recognizeTextItemsInRegion(wid, r, sidebarBox, @"sidebar", &ocrErr);
          if (ocrItems.count > 0) {
            chatsSource = @"ocr";
            for (WXTextItem *item in ocrItems) {
              [chatsOut addObject:@{
                @"name": item.text ?: @"",
                @"title": item.text ?: @"",
                @"selected": @NO,
                @"x": @(item.rect.origin.x),
                @"y": @(item.rect.origin.y),
                @"w": @(item.rect.size.width),
                @"h": @(item.rect.size.height),
              }];
            }
          } else if ([openMode isEqualToString:@"ocr"]) {
            fprintf(stderr, "%s\n", (ocrErr ?: @"OCR sidebar listing failed").UTF8String);
            return 6;
          } else if (!axTrusted) {
            fprintf(stderr,
                    "Accessibility permission missing and Vision OCR sidebar fallback failed (%s — check Screen Recording permission)\n",
                    (ocrErr ?: @"unavailable").UTF8String);
            return 5;
          }
        } else if (!axTrusted && [openMode isEqualToString:@"ax"]) {
          fprintf(stderr, "Accessibility permission required\n");
          return 5;
        }

        printJsonResult(@{
          @"count": @(chatsOut.count),
          @"source": chatsSource,
          @"chats": chatsOut,
        });
        return 0;
      }

      if (isHeader) {
        NSString *methodUsed = @"ocr";
        NSString *hdrErr = nil;
        NSString *observed = resolveHeaderTitle(verifyMode, pid, wid, r, headerBox,
                                                &methodUsed, &hdrErr);
        if (!observed.length) {
          fprintf(stderr, "%s\n", (hdrErr ?: @"header inspection failed").UTF8String);
          return ([verifyMode isEqualToString:@"ax"] && !AXIsProcessTrusted()) ? 5 : 6;
        }
        NSString *oneLine = [[observed componentsSeparatedByCharactersInSet:
            [NSCharacterSet newlineCharacterSet]] componentsJoinedByString:@" | "];
        printf("wid=%d header_box=(%.0f,%.0f,%.0f,%.0f) verify_method=%s header=%s\n",
               wid, headerBox.origin.x, headerBox.origin.y,
               headerBox.size.width, headerBox.size.height,
               methodUsed.UTF8String, oneLine.UTF8String);
        return 0;
      }

      if (isVerify) {
        NSString *methodUsed = @"ocr";
        NSString *hdrErr = nil;
        NSString *observed = resolveHeaderTitle(verifyMode, pid, wid, r, headerBox,
                                                &methodUsed, &hdrErr);
        if (!observed.length) {
          fprintf(stderr, "%s\n", (hdrErr ?: @"header verification failed").UTF8String);
          return ([verifyMode isEqualToString:@"ax"] && !AXIsProcessTrusted()) ? 5 : 6;
        }
        BOOL match = headerMatches(observed, arg2);
        NSString *oneLine = [[observed componentsSeparatedByCharactersInSet:
            [NSCharacterSet newlineCharacterSet]] componentsJoinedByString:@" | "];
        printf("match=%s verify_method=%s expected=%s observed=%s\n",
               match ? "true" : "false", methodUsed.UTF8String,
               arg2.UTF8String, oneLine.UTF8String);
        return match ? 0 : 6;
      }
    }

    // Mutating GUI actions acquire the advisory flock GUI lock.
    BOOL timedOut = NO;
    NSString *lockErr = nil;
    int lockFd = acquireGuiLock(&timedOut, &lockErr);
    if (lockFd == -1) {
      return failCommand(jsonMode, 8, jsonTarget, lockErr ?: @"failed to acquire GUI lock");
    }

    WXMutatingRequest *req = [[WXMutatingRequest alloc] init];
    req.isOpen = isOpen;
    req.isSend = isSend;
    req.isStage = isStage;
    req.isSendFile = isSendFile;
    req.jsonMode = jsonMode;
    req.arg2 = arg2;
    req.sendFilePaths = sendFilePaths;
    req.jsonTarget = jsonTarget;
    req.jsonName = jsonName;
    req.jsonBody = jsonBody;
    req.jsonAttachments = jsonAttachments;
    req.draftOnly = draftOnly || isStage;
    req.verifyMode = verifyMode;
    req.openMode = openMode;
    req.submitMode = submitMode;
    req.attachMode = attachMode;
    req.headerBox = headerBox;

    int rc = runMutatingCommand(req);
    releaseGuiLock(lockFd);
    return rc;
  }
}
