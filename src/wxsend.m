// wxsend — drive the official WeChat window with synthetic input events.
//
// Injection-free: this never patches, injects into, or modifies WeChat.
// It only posts CGEvent keyboard/mouse events to the logged-in window and
// optionally verifies the active chat header via single-window capture +
// Apple Vision OCR before pasting or clicking Send.
//
// Usage: wxsend bounds | header | verify <expected> | open <name> | send <body> | json
// json reads {"target","display_name","body"} on stdin (a transport contract
// compatible with wechat-mcp's CommandTransport).
#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>
#import <ImageIO/ImageIO.h>
#import <Vision/Vision.h>
#import <math.h>
#import <stdlib.h>
#import <string.h>
#import <unistd.h>

static double envDouble(const char *name, double fallback) {
  const char *v = getenv(name);
  if (!v || !*v) return fallback;
  char *end = NULL;
  double parsed = strtod(v, &end);
  if (end == v) return fallback;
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

// Find the main WeChat window (owner "Weixin"/"WeChat", layer 0, largest).
static int findWeChat(CGRect *rect, pid_t *pid, int *widOut) {
  CFArrayRef list = CGWindowListCopyWindowInfo(
      kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
  if (!list) return 0;
  int found = 0;
  double bestArea = 0;
  CGRect best = CGRectZero;
  pid_t bestPid = 0;
  int bestWid = 0;
  for (CFIndex i = 0; i < CFArrayGetCount(list); i++) {
    NSDictionary *d = (__bridge NSDictionary *)CFArrayGetValueAtIndex(list, i);
    NSString *owner = d[(__bridge id)kCGWindowOwnerName];
    if (!owner) continue;
    if (!([owner isEqualToString:@"Weixin"] || [owner isEqualToString:@"WeChat"] ||
          [owner containsString:@"WeChat"] || [owner containsString:@"Weixin"]))
      continue;
    NSNumber *layer = d[(__bridge id)kCGWindowLayer];
    if (layer && layer.intValue != 0) continue;
    CGRect r;
    if (!CGRectMakeWithDictionaryRepresentation(
            (__bridge CFDictionaryRef)d[(__bridge id)kCGWindowBounds], &r))
      continue;
    double area = r.size.width * r.size.height;
    if (area > bestArea) {
      bestArea = area;
      best = r;
      bestPid = (pid_t)[d[(__bridge id)kCGWindowOwnerPID] intValue];
      bestWid = (int)[d[(__bridge id)kCGWindowNumber] intValue];
      found = 1;
    }
  }
  CFRelease(list);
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
  if (@available(macOS 14.0, *)) {
    [app activateWithOptions:0];
  } else {
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    [app activateWithOptions:NSApplicationActivateIgnoringOtherApps];
#pragma clang diagnostic pop
  }
}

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

static NSString *ocrHeaderTitle(int wid, CGRect winRect, CGRect headerBoxPts,
                                NSString **errOut) {
  NSString *tmpPath = createTempPngPath();
  if (!tmpPath) {
    if (errOut) *errOut = @"failed to allocate temporary screenshot path";
    return nil;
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
    return nil;
  }
  NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
  [task waitUntilExit];
  NSString *scErr = [[[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding]
      stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];

  if (task.terminationStatus != 0) {
    if (errOut) {
      *errOut = [NSString stringWithFormat:@"screencapture failed (exit %d%@) — check Screen Recording permission",
                                           task.terminationStatus,
                                           scErr.length ? [NSString stringWithFormat:@": %@", scErr] : @""];
    }
    unlink(tmpPath.fileSystemRepresentation);
    return nil;
  }

  NSURL *url = [NSURL fileURLWithPath:tmpPath];
  CGImageSourceRef src = CGImageSourceCreateWithURL((__bridge CFURLRef)url, NULL);
  CGImageRef fullImg = src ? CGImageSourceCreateImageAtIndex(src, 0, NULL) : NULL;
  if (src) CFRelease(src);
  unlink(tmpPath.fileSystemRepresentation);

  if (!fullImg) {
    if (errOut) {
      *errOut = @"window capture returned empty image — check Screen Recording permission";
    }
    return nil;
  }

  size_t imgW = CGImageGetWidth(fullImg);
  size_t imgH = CGImageGetHeight(fullImg);
  double sx = (winRect.size.width > 0.0) ? ((double)imgW / winRect.size.width) : 1.0;
  double sy = (winRect.size.height > 0.0) ? ((double)imgH / winRect.size.height) : 1.0;

  double cx = fmax(0.0, fmin(headerBoxPts.origin.x, fmax(0.0, winRect.size.width - 1.0)));
  double cy = fmax(0.0, fmin(headerBoxPts.origin.y, fmax(0.0, winRect.size.height - 1.0)));
  double cw = fmax(1.0, fmin(headerBoxPts.size.width, winRect.size.width - cx));
  double ch = fmax(1.0, fmin(headerBoxPts.size.height, winRect.size.height - cy));

  CGRect cropPx = CGRectIntersection(
      CGRectMake(cx * sx, cy * sy, cw * sx, ch * sy),
      CGRectMake(0.0, 0.0, (double)imgW, (double)imgH));
  CGImageRef cropped = CGRectIsEmpty(cropPx) ? NULL : CGImageCreateWithImageInRect(fullImg, cropPx);
  CGImageRelease(fullImg);

  if (!cropped) {
    if (errOut) *errOut = @"failed to crop chat header region";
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

  NSMutableArray<NSString *> *lines = [NSMutableArray array];
  for (VNRecognizedTextObservation *obs in req.results) {
    VNRecognizedText *top = [obs topCandidates:1].firstObject;
    NSString *txt = [top.string
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (txt.length > 0) [lines addObject:txt];
  }
  return [lines componentsJoinedByString:@"\n"];
}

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

static void printJsonResult(NSDictionary *obj) {
  NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
  if (data) {
    NSString *s = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    printf("%s\n", s.UTF8String);
  }
}

static int failJsonAndStderr(int exitCode, NSString *target, NSString *detail) {
  fprintf(stderr, "%s\n", detail.UTF8String);
  printJsonResult(@{
    @"state": @"failed",
    @"target": target ?: @"",
    @"detail": detail ?: @"failed",
    @"exit_code": @(exitCode),
  });
  return exitCode;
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

int main(int argc, char **argv) {
  @autoreleasepool {
    if (argc < 2) {
      fprintf(stderr,
              "usage: bounds | header | verify <expected> | open <name> | send <body> | json\n");
      return 2;
    }
    NSString *cmd = [NSString stringWithUTF8String:argv[1]];
    if (!cmd) {
      fprintf(stderr, "invalid UTF-8 command\n");
      return 2;
    }
    BOOL isBounds = [cmd isEqualToString:@"bounds"];
    BOOL isHeader = [cmd isEqualToString:@"header"];
    BOOL isVerify = [cmd isEqualToString:@"verify"];
    BOOL isOpen = [cmd isEqualToString:@"open"];
    BOOL isSend = [cmd isEqualToString:@"send"];
    BOOL jsonMode = [cmd isEqualToString:@"json"];
    if (!(isBounds || isHeader || isVerify || isOpen || isSend || jsonMode)) {
      fprintf(stderr, "unknown command\n");
      return 2;
    }

    NSString *arg2 = nil;
    if (isVerify || isOpen || isSend) {
      if (argc < 3) {
        fprintf(stderr, "usage: wxsend %s <%s>\n",
                cmd.UTF8String, isSend ? "body" : "name");
        return 2;
      }
      arg2 = [NSString stringWithUTF8String:argv[2]];
      if (!arg2 || !arg2.length) {
        fprintf(stderr, "invalid or empty argument\n");
        return 2;
      }
    }

    NSString *jsonTarget = @"";
    NSString *jsonName = nil;
    NSString *jsonBody = nil;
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
      jsonBody = [jsonReq[@"body"] isKindOfClass:[NSString class]]
          ? jsonReq[@"body"]
          : @"";
      if (!jsonName.length || !jsonBody.length) {
        return failJsonAndStderr(2, jsonTarget, @"target/display_name and body are required");
      }
    }

    NSString *verifyMode = [envString("WS_VERIFY_TARGET", @"ocr") lowercaseString];
    NSString *openMode = [envString("WS_OPEN_MODE", @"search") lowercaseString];
    if (isOpen || isSend || jsonMode) {
      if (!([verifyMode isEqualToString:@"ocr"] || [verifyMode isEqualToString:@"off"])) {
        NSString *msg = [NSString
            stringWithFormat:@"invalid WS_VERIFY_TARGET: %@ (expected ocr or off)", verifyMode];
        if (jsonMode) return failJsonAndStderr(2, jsonTarget, msg);
        fprintf(stderr, "%s\n", msg.UTF8String);
        return 2;
      }
      if (!([openMode isEqualToString:@"search"] || [openMode isEqualToString:@"current"])) {
        NSString *msg = [NSString
            stringWithFormat:@"invalid WS_OPEN_MODE: %@ (expected search or current)", openMode];
        if (jsonMode) return failJsonAndStderr(2, jsonTarget, msg);
        fprintf(stderr, "%s\n", msg.UTF8String);
        return 2;
      }
    }

    CGRect r;
    pid_t pid = 0;
    int wid = 0;
    if (!findWeChat(&r, &pid, &wid)) {
      if (jsonMode) return failJsonAndStderr(3, jsonTarget, @"no WeChat window");
      fprintf(stderr, "no WeChat window\n");
      return 3;
    }

    if (isBounds) {
      printf("pid=%d wid=%d x=%.0f y=%.0f w=%.0f h=%.0f\n", pid, wid, r.origin.x, r.origin.y,
             r.size.width, r.size.height);
      return 0;
    }

    CGRect headerBox = CGRectMake(
        envDouble("WS_HEADER_DX", 310.0),
        envDouble("WS_HEADER_DY", 8.0),
        envDouble("WS_HEADER_W", 520.0),
        envDouble("WS_HEADER_H", 56.0));

    if (isHeader) {
      NSString *ocrErr = nil;
      NSString *observed = ocrHeaderTitle(wid, r, headerBox, &ocrErr);
      if (!observed) {
        fprintf(stderr, "%s\n", (ocrErr ?: @"OCR failed").UTF8String);
        return 6;
      }
      NSString *oneLine = [[observed componentsSeparatedByCharactersInSet:
          [NSCharacterSet newlineCharacterSet]] componentsJoinedByString:@" | "];
      printf("wid=%d header_box=(%.0f,%.0f,%.0f,%.0f) header=%s\n",
             wid, headerBox.origin.x, headerBox.origin.y,
             headerBox.size.width, headerBox.size.height,
             oneLine.UTF8String);
      return 0;
    }

    if (isVerify) {
      NSString *ocrErr = nil;
      NSString *observed = ocrHeaderTitle(wid, r, headerBox, &ocrErr);
      if (!observed) {
        fprintf(stderr, "%s\n", (ocrErr ?: @"OCR failed").UTF8String);
        return 6;
      }
      BOOL match = headerMatches(observed, arg2);
      NSString *oneLine = [[observed componentsSeparatedByCharactersInSet:
          [NSCharacterSet newlineCharacterSet]] componentsJoinedByString:@" | "];
      printf("match=%s expected=%s observed=%s\n",
             match ? "true" : "false", arg2.UTF8String, oneLine.UTF8String);
      return match ? 0 : 6;
    }

    // Safety: refuse to act on a minimized/tiny window (offsets would misfire).
    if (r.size.width < 900 || r.size.height < 600) {
      NSString *msg = [NSString
          stringWithFormat:@"WeChat window too small (%.0fx%.0f); resize it to a normal window first",
                           r.size.width, r.size.height];
      if (jsonMode) return failJsonAndStderr(4, jsonTarget, msg);
      fprintf(stderr, "%s\n", msg.UTF8String);
      return 4;
    }

    double minIdleSec = envDouble("WS_MIN_IDLE_SEC", 2.0);
    if (minIdleSec > 0.0) {
      double idleSec = CGEventSourceSecondsSinceLastEventType(
          kCGEventSourceStateHIDSystemState, kCGAnyInputEventType);
      if (idleSec < minIdleSec) {
        NSString *msg = [NSString
            stringWithFormat:@"user is actively using keyboard/mouse (idle=%.2fs < %.2fs); aborting",
                             idleSec, minIdleSec];
        if (jsonMode) return failJsonAndStderr(7, jsonTarget, msg);
        fprintf(stderr, "%s\n", msg.UTF8String);
        return 7;
      }
    }

    int jitterPct = envInt("WS_JITTER_PCT", 30);
    if (jitterPct < 0) jitterPct = 0;
    if (jitterPct > 60) jitterPct = 60;
    int useCmdF = envInt("WS_USE_CMDF", 1);

    // relative offsets (points), tunable via env
    double searchDX = envDouble("WS_SEARCH_DX", 163.0);
    double searchDY = envDouble("WS_SEARCH_DY", 22.0);
    double inputDX  = envDouble("WS_INPUT_DX", 565.0);
    double inputDYB = envDouble("WS_INPUT_DYB", 139.0);
    double sendDXR  = envDouble("WS_SEND_DXR", 50.0);
    double sendDYB  = envDouble("WS_SEND_DYB", 34.0);

    if (!AXIsProcessTrusted()) {
      NSString *msg = @"Accessibility permission required";
      if (jsonMode) return failJsonAndStderr(5, jsonTarget, msg);
      fprintf(stderr, "%s\n", msg.UTF8String);
      return 5;
    }

    activateApp(pid);
    sleepJitter(500000, jitterPct);
    NSRunningApplication *front = [[NSWorkspace sharedWorkspace] frontmostApplication];
    if (!front || front.processIdentifier != pid) {
      NSString *msg = @"WeChat is not frontmost after activate; aborting";
      if (jsonMode) return failJsonAndStderr(5, jsonTarget, msg);
      fprintf(stderr, "%s\n", msg.UTF8String);
      return 5;
    }

    if (isOpen) {
      performSearchOpen(arg2, r, searchDX, searchDY, useCmdF, jitterPct);
      if (![verifyMode isEqualToString:@"off"]) {
        NSString *ocrErr = nil;
        NSString *observed = ocrHeaderTitle(wid, r, headerBox, &ocrErr);
        if (!observed || !headerMatches(observed, arg2)) {
          postKeyCode(53, 0, jitterPct); /* Esc clears lingering search overlay */
          fprintf(stderr, "header verification failed: expected=%s observed=%s err=%s\n",
                  arg2.UTF8String, (observed ?: @"").UTF8String, (ocrErr ?: @"").UTF8String);
          return 6;
        }
      }
      printf("opened %s\n", arg2.UTF8String);
      return 0;
    }

    if (isSend) {
      clickAtJitter(r.origin.x + inputDX, r.origin.y + r.size.height - inputDYB, 3.0, jitterPct);
      sleepJitter(250000, jitterPct);
      pasteText(arg2, jitterPct);
      sleepJitter(350000, jitterPct);
      clickAtJitter(r.origin.x + r.size.width - sendDXR, r.origin.y + r.size.height - sendDYB,
                    2.0, jitterPct);
      sleepJitter(300000, jitterPct);
      printf("sent %s\n", arg2.UTF8String);
      return 0;
    }

    if (jsonMode) {
      if (![openMode isEqualToString:@"current"]) {
        performSearchOpen(jsonName, r, searchDX, searchDY, useCmdF, jitterPct);
      }

      if (![verifyMode isEqualToString:@"off"]) {
        NSString *ocrErr = nil;
        NSString *observed = ocrHeaderTitle(wid, r, headerBox, &ocrErr);
        if (!observed) {
          if (![openMode isEqualToString:@"current"]) {
            postKeyCode(53, 0, jitterPct);
          }
          return failJsonAndStderr(
              6, jsonTarget,
              ocrErr ?: @"OCR header verification failed before typing");
        }
        if (!headerMatches(observed, jsonName)) {
          if (![openMode isEqualToString:@"current"]) {
            postKeyCode(53, 0, jitterPct);
          }
          NSString *oneLine = [[observed componentsSeparatedByCharactersInSet:
              [NSCharacterSet newlineCharacterSet]] componentsJoinedByString:@" | "];
          return failJsonAndStderr(
              6, jsonTarget,
              [NSString stringWithFormat:@"header mismatch: expected=%@ observed=%@",
                                         jsonName, oneLine]);
        }
      }

      clickAtJitter(r.origin.x + inputDX, r.origin.y + r.size.height - inputDYB, 3.0, jitterPct);
      sleepJitter(250000, jitterPct);
      pasteText(jsonBody, jitterPct);
      sleepJitter(350000, jitterPct);
      clickAtJitter(r.origin.x + r.size.width - sendDXR, r.origin.y + r.size.height - sendDYB,
                    2.0, jitterPct);
      sleepJitter(300000, jitterPct);
      printJsonResult(@{
        @"state": @"sent",
        @"target": jsonTarget,
      });
      return 0;
    }

    fprintf(stderr, "unknown command\n");
    return 2;
  }
}
