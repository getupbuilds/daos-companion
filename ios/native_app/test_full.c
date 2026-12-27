
typedef void *ID;
typedef void *SEL;
extern void *objc_getClass(const char *);
extern void *sel_registerName(const char *);
extern void *objc_msgSend(void);
extern void *objc_allocateClassPair(void *, const char *, unsigned long);
extern void objc_registerClassPair(void *);
extern int class_addMethod(void *, void *, void *, const char *);
extern int UIApplicationMain(int, char**, void*, void*);

#define S(n) ((SEL)sel_registerName(n))
static ID m0(ID o, const char *s) { return ((ID(*)(ID,SEL))objc_msgSend)(o, S(s)); }
static ID m1(ID o, const char *s, ID a) { return ((ID(*)(ID,SEL,ID))objc_msgSend)(o, S(s), a); }
static ID NSSTR(const char *s) { return ((ID(*)(ID,SEL,const char*))objc_msgSend)(objc_getClass("NSString"), S("stringWithUTF8String:"), s); }
typedef struct { double x, y, w, h; } CGRect;
static ID mkView(ID cls, CGRect r) { return ((ID(*)(ID,SEL,CGRect))objc_msgSend)(m0(cls,"alloc"), S("initWithFrame:"), r); }
static void setFrame(ID v, CGRect r) { ((void(*)(ID,SEL,CGRect))objc_msgSend)(v, S("setFrame:"), r); }
static ID g_win = 0;

static unsigned char didFinish(ID self, SEL cmd, ID app, ID opts) {
    CGRect full = {0, 0, 667, 375};
    g_win = mkView(objc_getClass("UIWindow"), full);
    ID vc = m0(m0(objc_getClass("UIViewController"), "alloc"), "init");
    ID view = m0(vc, "view");
    setFrame(view, full);
    m1(view, "setBackgroundColor:", m0(objc_getClass("UIColor"), "blackColor"));
    ID lbl = mkView(objc_getClass("UILabel"), (CGRect){20, 150, 627, 60});
    m1(lbl, "setText:", NSSTR("原生 App 壳链路验证 OK!"));
    m1(lbl, "setTextColor:", m0(objc_getClass("UIColor"), "whiteColor"));
    ((void(*)(ID,SEL,unsigned long))objc_msgSend)(lbl, S("setTextAlignment:"), 1);
    ((ID(*)(ID,SEL,ID))objc_msgSend)(view, S("addSubview:"), lbl);
    m1(g_win, "setRootViewController:", vc);
    ((void(*)(ID,SEL,unsigned char))objc_msgSend)(g_win, S("setHidden:"), 0);
    m0(g_win, "makeKeyAndVisible");
    return 1;
}

int main(int argc, char **argv) {
    void *pool = m0(m0(objc_getClass("NSAutoreleasePool"), "alloc"), "init");
    void *cls = objc_allocateClassPair(objc_getClass("UIResponder"), "DaosAppDelegate", 0);
    class_addMethod(cls, S("application:didFinishLaunchingWithOptions:"), (void*)didFinish, "c@:@@");
    objc_registerClassPair(cls);
    return UIApplicationMain(argc, argv, 0, NSSTR("DaosAppDelegate"));
}
