// wxsend — drive the official WeChat window with synthetic input events.
//
// Injection-free: this never patches, injects into, or modifies WeChat.
// It only posts CGEvent keyboard/mouse events to the logged-in window.
//
// Usage: wxsend bounds | open <name> | send <body> | json
// json reads {"target","display_name","body"} on stdin (a transport contract
// compatible with wechat-mcp's CommandTransport).
#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>

static void postKeyCode(CGKeyCode code, CGEventFlags flags) {
  CGEventRef d = CGEventCreateKeyboardEvent(NULL, code, true);
  CGEventRef u = CGEventCreateKeyboardEvent(NULL, code, false);
  if (flags) { CGEventSetFlags(d, flags); CGEventSetFlags(u, flags); }
  CGEventPost(kCGHIDEventTap, d);
  usleep(25000);
  CGEventPost(kCGHIDEventTap, u);
  CFRelease(d); CFRelease(u);
}
static void clickAt(double x, double y) {
  CGPoint p = CGPointMake(x, y);
  CGEventRef mv = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, p, 0);
  CGEventPost(kCGHIDEventTap, mv); usleep(40000);
  CGEventRef dn = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, p, kCGMouseButtonLeft);
  CGEventRef up = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp, p, kCGMouseButtonLeft);
  CGEventPost(kCGHIDEventTap, dn); usleep(90000); CGEventPost(kCGHIDEventTap, up);
  CFRelease(mv); CFRelease(dn); CFRelease(up);
}
static void pasteText(NSString *s) {
  NSPasteboard *pb = [NSPasteboard generalPasteboard];
  [pb clearContents];
  [pb setString:s forType:NSPasteboardTypeString];
  usleep(30000);
  postKeyCode(9, kCGEventFlagMaskCommand); /* Cmd+V */
}

// Find the main WeChat window (owner "Weixin"/"WeChat", layer 0, largest).
static int findWeChat(CGRect *rect, pid_t *pid, int *widOut) {
  CFArrayRef list = CGWindowListCopyWindowInfo(
      kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
  if (!list) return 0;
  int found = 0; double bestArea = 0; CGRect best = CGRectZero; pid_t bestPid = 0;
  for (CFIndex i = 0; i < CFArrayGetCount(list); i++) {
    NSDictionary *d = (NSDictionary *)CFArrayGetValueAtIndex(list, i);
    NSString *owner = d[(id)kCGWindowOwnerName];
    if (!owner) continue;
    if (!([owner isEqualToString:@"Weixin"] || [owner isEqualToString:@"WeChat"] ||
          [owner containsString:@"WeChat"] || [owner containsString:@"Weixin"]))
      continue;
    NSNumber *layer = d[(id)kCGWindowLayer];
    if (layer && layer.intValue != 0) continue;
    CGRect r;
    if (!CGRectMakeWithDictionaryRepresentation((CFDictionaryRef)d[(id)kCGWindowBounds], &r))
      continue;
    double area = r.size.width * r.size.height;
    if (area > bestArea) {
      bestArea = area; best = r;
      bestPid = (pid_t)[d[(id)kCGWindowOwnerPID] intValue];
      if (widOut) *widOut = (int)[d[(id)kCGWindowNumber] intValue];
    }
    found = 1;
  }
  CFRelease(list);
  if (found) { *rect = best; *pid = bestPid; }
  return found;
}

static void activate(pid_t pid) {
  NSRunningApplication *app =
      [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
  if (app) [app activateWithOptions:NSApplicationActivateIgnoringOtherApps];
}

int main(int argc, char **argv) {
  @autoreleasepool {
    if (argc < 2) {
      fprintf(stderr, "usage: bounds | activate | open <name> | send <body> | json\n");
      return 2;
    }
    NSString *cmd = [NSString stringWithUTF8String:argv[1]];
    CGRect r; pid_t pid = 0; int wid = 0;
    if (!findWeChat(&r, &pid, &wid)) { fprintf(stderr, "no WeChat window\n"); return 3; }

    if ([cmd isEqualToString:@"bounds"]) {
      printf("pid=%d wid=%d x=%.0f y=%.0f w=%.0f h=%.0f\n", pid, wid, r.origin.x, r.origin.y,
             r.size.width, r.size.height);
      return 0;
    }

    // Safety: refuse to act on a minimized/tiny window (offsets would misfire).
    if (r.size.width < 900 || r.size.height < 600) {
      fprintf(stderr, "WeChat window too small (%.0fx%.0f); resize it to a normal window first\n",
              r.size.width, r.size.height);
      return 4;
    }

    // relative offsets (points), tunable via env
    double searchDX = getenv("WS_SEARCH_DX") ? atof(getenv("WS_SEARCH_DX")) : 163;
    double searchDY = getenv("WS_SEARCH_DY") ? atof(getenv("WS_SEARCH_DY")) : 22;
    double inputDX  = getenv("WS_INPUT_DX")  ? atof(getenv("WS_INPUT_DX"))  : 565;
    double inputDYB = getenv("WS_INPUT_DYB") ? atof(getenv("WS_INPUT_DYB")) : 139;
    double sendDXR  = getenv("WS_SEND_DXR")  ? atof(getenv("WS_SEND_DXR"))  : 50;
    double sendDYB  = getenv("WS_SEND_DYB")  ? atof(getenv("WS_SEND_DYB"))  : 34;

    activate(pid);
    usleep(500000);
    NSRunningApplication *front = [[NSWorkspace sharedWorkspace] frontmostApplication];
    if (!front || front.processIdentifier != pid) {
      fprintf(stderr, "WeChat is not frontmost after activate; aborting\n");
      return 5;
    }

    if ([cmd isEqualToString:@"open"] && argc > 2) {
      NSString *name = [NSString stringWithUTF8String:argv[2]];
      clickAt(r.origin.x + searchDX, r.origin.y + searchDY);
      usleep(300000);
      pasteText(name);
      usleep(400000);
      postKeyCode(36, 0); /* Return opens top result */
      usleep(600000);
      printf("opened %s\n", argv[2]);
      return 0;
    }
    if ([cmd isEqualToString:@"send"] && argc > 2) {
      NSString *body = [NSString stringWithUTF8String:argv[2]];
      clickAt(r.origin.x + inputDX, r.origin.y + r.size.height - inputDYB);
      usleep(250000);
      pasteText(body);
      usleep(350000);
      clickAt(r.origin.x + r.size.width - sendDXR, r.origin.y + r.size.height - sendDYB);
      usleep(300000);
      printf("sent %s\n", argv[2]);
      return 0;
    }
    if ([cmd isEqualToString:@"json"]) {
      NSData *in = [[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
      NSDictionary *req = [NSJSONSerialization JSONObjectWithData:in options:0 error:nil];
      NSString *name = req[@"display_name"];
      NSDictionary *meta = req[@"metadata"];
      if (!name && [meta isKindOfClass:[NSDictionary class]]) name = meta[@"display_name"];
      if (!name) name = req[@"target"] ?: @"";
      NSString *body = req[@"body"] ?: @"";
      clickAt(r.origin.x + searchDX, r.origin.y + searchDY);
      usleep(300000);
      pasteText(name);
      usleep(400000);
      postKeyCode(36, 0);
      usleep(700000);
      clickAt(r.origin.x + inputDX, r.origin.y + r.size.height - inputDYB);
      usleep(250000);
      pasteText(body);
      usleep(350000);
      clickAt(r.origin.x + r.size.width - sendDXR, r.origin.y + r.size.height - sendDYB);
      usleep(300000);
      printf("{\"state\":\"sent\",\"target\":\"%s\"}\n", [req[@"target"] UTF8String] ?: "");
      return 0;
    }
    fprintf(stderr, "unknown command\n");
    return 2;
  }
}
