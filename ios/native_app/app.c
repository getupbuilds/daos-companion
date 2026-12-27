#include <stddef.h>
#include <stdint.h>

typedef struct { double x, y; } CGPoint;
typedef struct { double width, height; } CGSize;
typedef struct { CGPoint origin; CGSize size; } CGRect;

extern void *objc_getClass(const char *);
extern void *sel_registerName(const char *);
extern void *objc_msgSend(void *, void *, ...);
extern void *objc_allocateClassPair(void *, const char *, size_t);
extern void objc_registerClassPair(void *);
extern int class_addMethod(void *, void *, void *, const char *);
extern int UIApplicationMain(int, char **, const char *, const char *);
extern void *fopen(const char *, const char *);
extern size_t fwrite(const void *, size_t, size_t, void *);
extern int fclose(void *);
extern size_t fread(void *, size_t, size_t, void *);
extern int remove(const char *);
extern int snprintf(char *, size_t, const char *, ...);
extern unsigned long strlen(const char *);


extern int setenv(const char *, const char *, int);
extern int mkdir(const char *, unsigned int);

#define S(n) sel_registerName(n)

static void *g_webview = 0;
static void *g_window = 0;

static void *nsstr(const char *s) {
    return ((void *(*)(void *, void *, const char *))objc_msgSend)(
        objc_getClass("NSString"), S("stringWithUTF8String:"), s);
}

static void *msg0(void *o, const char *sel_name) {
    return ((void *(*)(void *, void *))objc_msgSend)(o, S(sel_name));
}

static void *msg1_id(void *o, const char *sel_name, void *a) {
    return ((void *(*)(void *, void *, void *))objc_msgSend)(o, S(sel_name), a);
}

static void msg1_bool(void *o, const char *sel_name, signed char a) {
    ((void (*)(void *, void *, signed char))objc_msgSend)(o, S(sel_name), a);
}

static void write_diag(const char *tag, const char *str) {
    void *f = fopen("/tmp/daos_diag.txt", "a");
    if (f) {
        char buf[1024];
        int n = snprintf(buf, sizeof(buf), "[%s] %s\n", tag, str ? str : "(null)");
        fwrite(buf, 1, (size_t)n, f);
        fclose(f);
    }
}


// WKPermissionDecision: Prompt=0, Grant=1, Deny=2 -> 直接给自家网页 Grant
static void vc_media_permission(void *self, void *cmd, void *wv, void *origin, void *frame, unsigned long type, void *decision_handler) {
    (void)self; (void)cmd; (void)wv; (void)origin; (void)frame; (void)type;
    if (decision_handler) {
        void **blk_ptr = (void **)decision_handler;
        void (*invoke_fn)(void *, long long) = (void (*)(void *, long long))blk_ptr[2];
        if (invoke_fn) invoke_fn(decision_handler, 1);
    }
    write_diag("CAM_PERM", "granted media capture");
}

static void vc_js_alert(void *self, void *cmd, void *wv, void *msg, void *frame, void *completion_handler) {
    (void)self; (void)cmd; (void)wv; (void)msg; (void)frame;
    if (completion_handler) {
        void **blk_ptr = (void **)completion_handler;
        void (*invoke_fn)(void *) = (void (*)(void *))blk_ptr[2];
        if (invoke_fn) invoke_fn(completion_handler);
    }
}

// 启动时主动触发系统相机权限申请（让 TCC 有正常弹窗/记录流程）
static void cam_auth_cb(void *blk, signed char granted) {
    (void)blk;
    write_diag("AVCAM_AUTH", granted ? "granted" : "denied_or_callback");
}

typedef struct {
    void *isa;
    int flags;
    int reserved;
    void *invoke;
    void *descriptor;
} CamBlock;

extern void *dlsym(void *, const char *);
static unsigned long cam_blk_desc[2] = {0, sizeof(CamBlock)};

static void request_camera_access_early(void) {
    void *av_cls = objc_getClass("AVCaptureDevice");
    if (!av_cls) { write_diag("AVCAM", "no class"); return; }
    static CamBlock blk;
    blk.isa = dlsym((void *)-2, "_NSConcreteGlobalBlock");
    blk.flags = 0x10000000; // BLOCK_IS_GLOBAL
    blk.reserved = 0;
    blk.invoke = (void *)cam_auth_cb;
    blk.descriptor = cam_blk_desc;
    ((void (*)(void *, void *, void *, void *))objc_msgSend)(
        av_cls, S("requestAccessForMediaType:completionHandler:"), nsstr("vide"), (void *)&blk);
}

static void set_idle_timer_disabled(signed char disabled) {
    void *app = msg0(objc_getClass("UIApplication"), "sharedApplication");
    msg1_bool(app, "setIdleTimerDisabled:", disabled);
}

static signed char did_finish_launching(void *self, void *cmd, void *app, void *opts) {
    (void)self; (void)cmd; (void)app; (void)opts;
    mkdir("/var/tmp/daos_app_home", 0755);
    setenv("HOME", "/var/tmp/daos_app_home", 1);
    setenv("CFFIXED_USER_HOME", "/var/tmp/daos_app_home", 1);
    write_diag("ENV_HOME_SET", "/var/tmp/daos_app_home");
    void *screen = msg0(objc_getClass("UIScreen"), "mainScreen");
    CGRect bounds = ((CGRect (*)(void *, void *))objc_msgSend)(screen, S("bounds"));

    void *window = ((void *(*)(void *, void *, CGRect))objc_msgSend)(
        msg0(objc_getClass("UIWindow"), "alloc"), S("initWithFrame:"), bounds);
    g_window = window;

    void *vc = msg0(msg0(objc_getClass("DaosViewController"), "alloc"), "init");
    ((void (*)(void *, void *, void *))objc_msgSend)(window, S("setRootViewController:"), vc);
    msg0(window, "makeKeyAndVisible");
    set_idle_timer_disabled(1);
    request_camera_access_early();
    return 1;
}

static void vc_view_did_load(void *self, void *cmd) {
    (void)cmd;
    void *view = msg0(self, "view");
    void *black = msg0(objc_getClass("UIColor"), "blackColor");
    ((void (*)(void *, void *, void *))objc_msgSend)(view, S("setBackgroundColor:"), black);

    CGRect bounds = ((CGRect (*)(void *, void *))objc_msgSend)(view, S("bounds"));
    char bbuf[128];
    snprintf(bbuf, sizeof(bbuf), "view bounds=%.1fx%.1f origin=%.1f,%.1f",
             bounds.size.width, bounds.size.height, bounds.origin.x, bounds.origin.y);
    write_diag("VDL_BOUNDS", bbuf);

    void *config = msg0(msg0(objc_getClass("WKWebViewConfiguration"), "alloc"), "init");
    void *npds = msg0(objc_getClass("WKWebsiteDataStore"), "nonPersistentDataStore");
    if (npds) {
        ((void (*)(void *, void *, void *))objc_msgSend)(config, S("setWebsiteDataStore:"), npds);
        write_diag("STORE", "set nonPersistentDataStore");
    }
    msg1_bool(config, "setAllowsInlineMediaPlayback:", 1);
    ((void (*)(void *, void *, unsigned long))objc_msgSend)(
        config, S("setMediaTypesRequiringUserActionForPlayback:"), 0UL);
    void *prefs = msg0(config, "preferences");
    if (prefs) {
        msg1_bool(prefs, "setJavaScriptEnabled:", 1);
    }

    void *wv = ((void *(*)(void *, void *, CGRect, void *))objc_msgSend)(
        msg0(objc_getClass("WKWebView"), "alloc"), S("initWithFrame:configuration:"), bounds, config);
    g_webview = wv;

    ((void (*)(void *, void *, unsigned long))objc_msgSend)(wv, S("setAutoresizingMask:"), 18UL);
    ((void (*)(void *, void *, void *))objc_msgSend)(wv, S("setBackgroundColor:"), black);
    msg1_bool(wv, "setOpaque:", 0);
    msg1_bool(wv, "setAllowsBackForwardNavigationGestures:", 0);

    void *scroll_view = msg0(wv, "scrollView");
    if (scroll_view) {
        msg1_bool(scroll_view, "setBounces:", 0);
        msg1_bool(scroll_view, "setScrollEnabled:", 0);
    }

    ((void (*)(void *, void *, void *))objc_msgSend)(view, S("addSubview:"), wv);
    ((void (*)(void *, void *, void *))objc_msgSend)(wv, S("setNavigationDelegate:"), self);
    ((void (*)(void *, void *, void *))objc_msgSend)(wv, S("setUIDelegate:"), self);

    void *url = ((void *(*)(void *, void *, void *))objc_msgSend)(
        objc_getClass("NSURL"), S("URLWithString:"),
        nsstr("http://localhost:8899/app_index.html?native=1&autocam=1"));
    void *req = msg1_id(objc_getClass("NSURLRequest"), "requestWithURL:", url);
    msg1_id(wv, "loadRequest:", req);

    set_idle_timer_disabled(1);
    msg0(self, "setNeedsStatusBarAppearanceUpdate");

    ((void *(*)(void *, void *, double, void *, void *, void *, signed char))objc_msgSend)(
        objc_getClass("NSTimer"), S("scheduledTimerWithTimeInterval:target:selector:userInfo:repeats:"),
        4.0, self, S("diagCheck"), (void *)0, (signed char)0);

    ((void *(*)(void *, void *, double, void *, void *, void *, signed char))objc_msgSend)(
        objc_getClass("NSTimer"), S("scheduledTimerWithTimeInterval:target:selector:userInfo:repeats:"),
        5.0, self, S("diagCamEnv"), (void *)0, (signed char)1);

    void *nc = msg0(objc_getClass("NSNotificationCenter"), "defaultCenter");
    ((void (*)(void *, void *, void *, void *, void *, void *))objc_msgSend)(
        nc, S("addObserver:selector:name:object:"),
        self, S("onEnterBackground:"),
        nsstr("UIApplicationDidEnterBackgroundNotification"), (void *)0);
}

static void vc_diag_check(void *self, void *cmd, void *timer) {
    (void)self; (void)cmd; (void)timer;
    if (!g_webview) { write_diag("WV", "null"); return; }
    void *title = msg0(g_webview, "title");
    write_diag("WV_TITLE", title ? ((const char *(*)(void *, void *))objc_msgSend)(title, S("UTF8String")) : "(nil)");
    void *url = msg0(g_webview, "URL");
    if (url) {
        void *abs = msg0(url, "absoluteString");
        write_diag("WV_URL", ((const char *(*)(void *, void *))objc_msgSend)(abs, S("UTF8String")));
    } else {
        write_diag("WV_URL", "(nil)");
    }
    double prog = ((double (*)(void *, void *))objc_msgSend)(g_webview, S("estimatedProgress"));
    signed char loading = ((signed char (*)(void *, void *))objc_msgSend)(g_webview, S("isLoading"));
    char b[128];
    snprintf(b, sizeof(b), "progress=%.2f isLoading=%d hidden=%d alpha=%.2f",
             prog, (int)loading,
             (int)((signed char (*)(void *, void *))objc_msgSend)(g_webview, S("isHidden")),
             ((double (*)(void *, void *))objc_msgSend)(g_webview, S("alpha")));
    write_diag("WV_STATE", b);
}

static void vc_view_did_layout(void *self, void *cmd) {
    (void)cmd;
    void *view = msg0(self, "view");
    CGRect b = ((CGRect (*)(void *, void *))objc_msgSend)(view, S("bounds"));
    char bbuf[128];
    snprintf(bbuf, sizeof(bbuf), "layout view bounds=%.1fx%.1f origin=%.1f,%.1f",
             b.size.width, b.size.height, b.origin.x, b.origin.y);
    write_diag("LAYOUT", bbuf);
    if (g_webview) {
        ((void (*)(void *, void *, CGRect))objc_msgSend)(g_webview, S("setFrame:"), b);
    }
}

static unsigned long long vc_supported_orientations(void *self, void *cmd) {
    (void)self; (void)cmd;
    return 24ULL;
}

static signed char vc_should_autorotate(void *self, void *cmd) {
    (void)self; (void)cmd;
    return 1;
}

static signed char vc_prefers_status_bar_hidden(void *self, void *cmd) {
    (void)self; (void)cmd;
    return 1;
}

static void vc_view_will_appear(void *self, void *cmd, signed char animated) {
    (void)self; (void)cmd; (void)animated;
    set_idle_timer_disabled(1);
}

static void vc_on_enter_background(void *self, void *cmd, void *notification) {
    (void)self; (void)cmd; (void)notification;
    if (g_webview) {
        ((void (*)(void *, void *, void *, void *))objc_msgSend)(
            g_webview, S("evaluateJavaScript:completionHandler:"),
            nsstr("window.nativeStopAll && window.nativeStopAll();"), (void *)0);
    }
}


static void vc_nav_failed(void *self, void *cmd, void *wv, void *nav, void *err) {
    (void)self; (void)cmd; (void)wv; (void)nav;
    if (err) {
        long code = ((long (*)(void *, void *))objc_msgSend)(err, S("code"));
        void *desc = msg0(err, "localizedDescription");
        const char *dp = desc ? ((const char *(*)(void *, void *))objc_msgSend)(desc, S("UTF8String")) : "";
        char b[512];
        snprintf(b, sizeof(b), "code=%ld desc=%s", code, dp);
        write_diag("NAV_FAIL", b);
    } else {
        write_diag("NAV_FAIL", "err is nil");
    }
}


static void write_text_file(const char *path, void *str_obj) {
    if (!str_obj) return;
    const char *s = ((const char *(*)(void *, void *))objc_msgSend)(str_obj, S("UTF8String"));
    if (!s) return;
    void *f = fopen(path, "wb");
    if (f) { fwrite(s, 1, strlen(s), f); fclose(f); }
}
static void cam_env_result_cb2(void *blk, void *result, void *err) {
    (void)blk; (void)err;
    write_text_file("/tmp/daos_cam_env.txt", result);
}
typedef struct {
    void *isa; int flags; int reserved; void *invoke; void *descriptor;
} CamEnvBlock2;
static unsigned long cam_env_desc2[2] = {0, sizeof(CamEnvBlock2)};
static void eval_result_cb(void *blk, void *result, void *err) {
    (void)blk;
    if (err) {
        void *desc = msg0(err, "localizedDescription");
        write_text_file("/tmp/daos_eval_out.txt", desc);
        return;
    }
    if (!result) return;
    if (objc_getClass("NSString") && ((signed char (*)(void*, void*, void*))objc_msgSend)(result, S("isKindOfClass:"), objc_getClass("NSString"))) {
        write_text_file("/tmp/daos_eval_out.txt", result);
    } else {
        void *desc = msg0(result, "description");
        write_text_file("/tmp/daos_eval_out.txt", desc);
    }
}
static void vc_diag_cam_env(void *self, void *cmd, void *timer) {
    (void)self; (void)cmd; (void)timer;
    if (!g_webview) return;
    void *js = nsstr("(function(){var v=document.getElementById('camVideo');return JSON.stringify({secure:window.isSecureContext,hasMedia:!!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia),caption:(document.getElementById('orbCaption')?document.getElementById('orbCaption').textContent:''),btn:(document.getElementById('camBtn')?document.getElementById('camBtn').textContent:''),camWanted:(typeof camWanted!=='undefined'?camWanted:null),hasStream:!!(typeof camStream!=='undefined'&&camStream),vw:(v?v.videoWidth:0),err:(window.__camLastErr||'')})})();");
    static CamEnvBlock2 b;
    b.isa = dlsym((void *)-2, "_NSConcreteGlobalBlock");
    b.flags = 0x10000000; b.reserved = 0;
    b.invoke = (void *)cam_env_result_cb2;
    b.descriptor = cam_env_desc2;
    ((void (*)(void *, void *, void *, void *))objc_msgSend)(
        g_webview, S("evaluateJavaScript:completionHandler:"), js, (void *)&b);
}

int main(int argc, char **argv) {
    void *vc_cls = objc_allocateClassPair(objc_getClass("UIViewController"), "DaosViewController", 0);
    class_addMethod(vc_cls, S("viewDidLoad"), (void *)vc_view_did_load, "v@:");
    class_addMethod(vc_cls, S("supportedInterfaceOrientations"), (void *)vc_supported_orientations, "Q@:");
    class_addMethod(vc_cls, S("shouldAutorotate"), (void *)vc_should_autorotate, "c@:");
    class_addMethod(vc_cls, S("prefersStatusBarHidden"), (void *)vc_prefers_status_bar_hidden, "c@:");
    class_addMethod(vc_cls, S("viewWillAppear:"), (void *)vc_view_will_appear, "v@:c");
    class_addMethod(vc_cls, S("onEnterBackground:"), (void *)vc_on_enter_background, "v@:@");
    class_addMethod(vc_cls, S("diagCheck"), (void *)vc_diag_check, "v@:@");
    class_addMethod(vc_cls, S("diagCamEnv"), (void *)vc_diag_cam_env, "v@:@");
    class_addMethod(vc_cls, S("webView:requestMediaCapturePermissionForOrigin:initiatedByFrame:type:decisionHandler:"), (void *)vc_media_permission, "v@:@@@@");
    class_addMethod(vc_cls, S("webView:runJavaScriptAlertPanelWithMessage:initiatedByFrame:completionHandler:"), (void *)vc_js_alert, "v@:@@@@");
    class_addMethod(vc_cls, S("viewDidLayoutSubviews"), (void *)vc_view_did_layout, "v@:");
    class_addMethod(vc_cls, S("webView:didFailProvisionalNavigation:withError:"), (void *)vc_nav_failed, "v@:@@@");
    class_addMethod(vc_cls, S("webView:didFailNavigation:withError:"), (void *)vc_nav_failed, "v@:@@@");
    objc_registerClassPair(vc_cls);

    void *app_cls = objc_allocateClassPair(objc_getClass("UIResponder"), "DaosAppDelegate", 0);
    class_addMethod(app_cls, S("application:didFinishLaunchingWithOptions:"),
                    (void *)did_finish_launching, "c@:@@");
    objc_registerClassPair(app_cls);

    return UIApplicationMain(argc, argv, (const char *)0, (const char *)nsstr("DaosAppDelegate"));
}
