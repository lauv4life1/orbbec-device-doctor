import static com.android.tools.smali.dexlib2.Opcode.*;

import com.android.tools.smali.dexlib2.AccessFlags;
import com.android.tools.smali.dexlib2.DexFileFactory;
import com.android.tools.smali.dexlib2.builder.MethodImplementationBuilder;
import com.android.tools.smali.dexlib2.builder.MutableMethodImplementation;
import com.android.tools.smali.dexlib2.builder.instruction.*;
import com.android.tools.smali.dexlib2.iface.*;
import com.android.tools.smali.dexlib2.iface.instruction.Instruction;
import com.android.tools.smali.dexlib2.iface.instruction.OneRegisterInstruction;
import com.android.tools.smali.dexlib2.iface.instruction.ReferenceInstruction;
import com.android.tools.smali.dexlib2.iface.reference.MethodReference;
import com.android.tools.smali.dexlib2.immutable.*;
import com.android.tools.smali.dexlib2.immutable.reference.*;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;

/**
 * dexlib2 补丁器（v2.7）：在 v2.6 landscape.dex 基础上注入 DoctorV27Native，
 * 并修补返回键保护、原子保存/分享报告、导入缓存清理、WebView 权限来源校验、JSch 日志降噪。
 */
public final class DoctorV27Patch {
    private static final String ACTIVITY = "Lcom/orbbeccap/doctor/MainActivity;";
    private static final String BRIDGE = "Lcom/orbbeccap/doctor/MainActivity$Bridge;";
    private static final String CHROME_CLIENT = "Lcom/orbbeccap/doctor/MainActivity$3;";
    private static final String SSH_LOGGER = "Lcom/orbbeccap/doctor/SshBridge$1;";
    private static final String NATIVE = "Lcom/orbbeccap/doctor/DoctorV27Native;";
    private static final String WEB_VIEW = "Landroid/webkit/WebView;";
    private static final String LINEAR_LAYOUT = "Landroid/widget/LinearLayout;";

    private static final ImmutableFieldReference F_CAMERA_OVERLAY =
        new ImmutableFieldReference(ACTIVITY, "cameraOverlay", LINEAR_LAYOUT);
    private static final ImmutableFieldReference F_WEB =
        new ImmutableFieldReference(ACTIVITY, "web", WEB_VIEW);
    private static final ImmutableFieldReference F_BRIDGE_OUTER =
        new ImmutableFieldReference(BRIDGE, "this$0", ACTIVITY);

    private static MethodImplementation buildOnBackPressed() {
        // v0 临时, v1 临时, p0 是 v2 (this: MainActivity)
        var code = new MethodImplementationBuilder(3);
        var checkWeb = code.getLabel("check_web");
        var delegateJs = code.getLabel("delegate_js");

        // if (cameraOverlay != null && cameraOverlay.getVisibility() == 0) { closeCameraPreview(); return; }
        code.addInstruction(new BuilderInstruction22c(IGET_OBJECT, 0, 2, F_CAMERA_OVERLAY));
        code.addInstruction(new BuilderInstruction21t(IF_EQZ, 0, checkWeb));
        var getVis = new ImmutableMethodReference(LINEAR_LAYOUT, "getVisibility", List.of(), "I");
        code.addInstruction(new BuilderInstruction35c(INVOKE_VIRTUAL, 1, 0, 0, 0, 0, 0, getVis));
        code.addInstruction(new BuilderInstruction11x(MOVE_RESULT, 0));
        code.addInstruction(new BuilderInstruction21t(IF_NEZ, 0, checkWeb));
        var closeCam = new ImmutableMethodReference(ACTIVITY, "closeCameraPreview", List.of(), "V");
        code.addInstruction(new BuilderInstruction35c(INVOKE_DIRECT, 1, 2, 0, 0, 0, 0, closeCam));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));

        // if (web != null && web.canGoBack()) { web.goBack(); return; }
        code.addLabel("check_web");
        code.addInstruction(new BuilderInstruction22c(IGET_OBJECT, 0, 2, F_WEB));
        code.addInstruction(new BuilderInstruction21t(IF_EQZ, 0, delegateJs));
        var canGoBack = new ImmutableMethodReference(WEB_VIEW, "canGoBack", List.of(), "Z");
        code.addInstruction(new BuilderInstruction35c(INVOKE_VIRTUAL, 1, 0, 0, 0, 0, 0, canGoBack));
        code.addInstruction(new BuilderInstruction11x(MOVE_RESULT, 1));
        code.addInstruction(new BuilderInstruction21t(IF_EQZ, 1, delegateJs));
        var goBack = new ImmutableMethodReference(WEB_VIEW, "goBack", List.of(), "V");
        code.addInstruction(new BuilderInstruction35c(INVOKE_VIRTUAL, 1, 0, 0, 0, 0, 0, goBack));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));

        // DoctorV27Native.handleBackPressed(this, this.web);
        code.addLabel("delegate_js");
        code.addInstruction(new BuilderInstruction22c(IGET_OBJECT, 0, 2, F_WEB));
        var handleBack = new ImmutableMethodReference(
            NATIVE, "handleBackPressed", List.of("Landroid/app/Activity;", WEB_VIEW), "V");
        code.addInstruction(new BuilderInstruction35c(INVOKE_STATIC, 2, 2, 0, 0, 0, 0, handleBack));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));
        return code.getMethodImplementation();
    }

    private static MethodImplementation patchOnCreateInit(Method method) {
        var code = new MutableMethodImplementation(method.getImplementation());
        // onCreate(Bundle): p0 = regCount - 2 (this: MainActivity)
        int thisReg = code.getRegisterCount() - 2;
        var initRef = new ImmutableMethodReference(NATIVE, "init", List.of("Landroid/content/Context;"), "V");
        code.addInstruction(0, new BuilderInstruction35c(INVOKE_STATIC, 1, thisReg, 0, 0, 0, 0, initRef));
        return code;
    }

    private static MethodImplementation patchImportCleanup(Method method) {
        var code = new MutableMethodImplementation(method.getImplementation());
        var insns = code.getInstructions();
        int insertAt = -1;
        for (int i = 0; i < insns.size() - 1; i++) {
            Instruction inst = insns.get(i);
            if (inst instanceof ReferenceInstruction ref
                    && ref.getReference() instanceof MethodReference mr
                    && mr.getName().equals("queryDisplayName")) {
                // next instruction must be move-result-object v1
                Instruction next = insns.get(i + 1);
                if (next.getOpcode() == MOVE_RESULT_OBJECT
                        && next instanceof OneRegisterInstruction ori
                        && ori.getRegisterA() == 1) {
                    insertAt = i + 2;
                    break;
                }
            }
        }
        if (insertAt < 0) {
            throw new IllegalStateException("Could not verify queryDisplayName -> v1 in lambda$onActivityResult$5");
        }
        var cleanup = new ImmutableMethodReference(
            NATIVE, "cleanupOldImports", List.of("Ljava/io/File;", "Ljava/lang/String;"), "V");
        code.addInstruction(insertAt, new BuilderInstruction35c(INVOKE_STATIC, 2, 0, 1, 0, 0, 0, cleanup));
        return code;
    }

    private static MethodImplementation buildSaveOrShare(boolean shareAfter) {
        // v0=activity, v1=web, v2=shareFlag; params: v3=this(Bridge), v4=filename, v5=html
        var code = new MethodImplementationBuilder(6);
        code.addInstruction(new BuilderInstruction22c(IGET_OBJECT, 0, 3, F_BRIDGE_OUTER));
        var getWeb = new ImmutableMethodReference(ACTIVITY, "-$$Nest$fgetweb", List.of(ACTIVITY), WEB_VIEW);
        code.addInstruction(new BuilderInstruction35c(INVOKE_STATIC, 1, 0, 0, 0, 0, 0, getWeb));
        code.addInstruction(new BuilderInstruction11x(MOVE_RESULT_OBJECT, 1));
        code.addInstruction(new BuilderInstruction11n(CONST_4, 2, shareAfter ? 1 : 0));
        var saveOrShare = new ImmutableMethodReference(
            NATIVE,
            "saveOrShareHtml",
            List.of("Landroid/app/Activity;", WEB_VIEW, "Ljava/lang/String;", "Ljava/lang/String;", "Z"),
            "V"
        );
        code.addInstruction(new BuilderInstruction35c(INVOKE_STATIC, 5, 0, 1, 4, 5, 2, saveOrShare));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));
        return code.getMethodImplementation();
    }

    private static MethodImplementation buildOpenWifiSettings() {
        // v0=activity; params: v1=this(Bridge)
        var code = new MethodImplementationBuilder(2);
        code.addInstruction(new BuilderInstruction22c(IGET_OBJECT, 0, 1, F_BRIDGE_OUTER));
        var fn = new ImmutableMethodReference(NATIVE, "openWifiSettings", List.of("Landroid/app/Activity;"), "V");
        code.addInstruction(new BuilderInstruction35c(INVOKE_STATIC, 1, 0, 0, 0, 0, 0, fn));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));
        return code.getMethodImplementation();
    }

    private static MethodImplementation buildCopyText() {
        // v0=activity; params: v1=this(Bridge), v2=text
        var code = new MethodImplementationBuilder(3);
        code.addInstruction(new BuilderInstruction22c(IGET_OBJECT, 0, 1, F_BRIDGE_OUTER));
        var fn = new ImmutableMethodReference(NATIVE, "copyText", List.of("Landroid/app/Activity;", "Ljava/lang/String;"), "V");
        code.addInstruction(new BuilderInstruction35c(INVOKE_STATIC, 2, 0, 2, 0, 0, 0, fn));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));
        return code.getMethodImplementation();
    }

    private static MethodImplementation buildPermissionGuard() {
        // p0 = v0 (PermissionRequest)
        var code = new MethodImplementationBuilder(1);
        var guard = new ImmutableMethodReference(
            NATIVE, "handlePermissionRequest", List.of("Landroid/webkit/PermissionRequest;"), "V");
        code.addInstruction(new BuilderInstruction35c(INVOKE_STATIC, 1, 0, 0, 0, 0, 0, guard));
        code.addInstruction(new BuilderInstruction10x(RETURN_VOID));
        return code.getMethodImplementation();
    }

    private static MethodImplementation buildSshIsEnabled() {
        // v0=const/result; params: v1=this, v2=level; return level >= 2
        var code = new MethodImplementationBuilder(3);
        var yes = code.getLabel("yes");
        code.addInstruction(new BuilderInstruction11n(CONST_4, 0, 2));
        code.addInstruction(new BuilderInstruction22t(IF_GE, 2, 0, yes));
        code.addInstruction(new BuilderInstruction11n(CONST_4, 0, 0));
        code.addInstruction(new BuilderInstruction11x(RETURN, 0));
        code.addLabel("yes");
        code.addInstruction(new BuilderInstruction11n(CONST_4, 0, 1));
        code.addInstruction(new BuilderInstruction11x(RETURN, 0));
        return code.getMethodImplementation();
    }

    private static ClassDef patchMainActivity(ClassDef cls) {
        // Verify closeCameraPreview is private (required by INVOKE_DIRECT in buildOnBackPressed) and -$$Nest$fgetweb exists
        boolean hasPrivateClose = false;
        boolean hasNestGetWeb = false;
        for (Method m : cls.getMethods()) {
            if (m.getName().equals("closeCameraPreview") && AccessFlags.PRIVATE.isSet(m.getAccessFlags())) {
                hasPrivateClose = true;
            }
            if (m.getName().equals("-$$Nest$fgetweb") && AccessFlags.STATIC.isSet(m.getAccessFlags())) {
                hasNestGetWeb = true;
            }
        }
        if (!hasPrivateClose || !hasNestGetWeb) {
            throw new IllegalStateException("MainActivity invariant failed: close=" + hasPrivateClose + " web=" + hasNestGetWeb);
        }

        var methods = new ArrayList<Method>();
        int patched = 0;
        for (Method m : cls.getMethods()) {
            if (m.getName().equals("onCreate")) {
                methods.add(new ImmutableMethod(m.getDefiningClass(), m.getName(), m.getParameters(),
                    m.getReturnType(), m.getAccessFlags(), m.getAnnotations(), m.getHiddenApiRestrictions(),
                    patchOnCreateInit(m)));
                patched++;
            } else if (m.getName().equals("onBackPressed")) {
                methods.add(new ImmutableMethod(m.getDefiningClass(), m.getName(), m.getParameters(),
                    m.getReturnType(), m.getAccessFlags(), m.getAnnotations(), m.getHiddenApiRestrictions(),
                    buildOnBackPressed()));
                patched++;
            } else if (m.getName().equals("lambda$onActivityResult$5")) {
                methods.add(new ImmutableMethod(m.getDefiningClass(), m.getName(), m.getParameters(),
                    m.getReturnType(), m.getAccessFlags(), m.getAnnotations(), m.getHiddenApiRestrictions(),
                    patchImportCleanup(m)));
                patched++;
            } else {
                methods.add(m);
            }
        }
        if (patched != 3) throw new IllegalStateException("MainActivity patch count=" + patched);
        return new ImmutableClassDef(cls.getType(), cls.getAccessFlags(), cls.getSuperclass(),
            cls.getInterfaces(), cls.getSourceFile(), cls.getAnnotations(), cls.getFields(), methods);
    }

    private static ClassDef patchBridge(ClassDef cls) {
        var methods = new ArrayList<Method>();
        Set<? extends Annotation> jsIfaceAnnots = null;
        boolean replacedSave = false;
        for (Method m : cls.getMethods()) {
            if (m.getName().equals("saveHtml")) {
                jsIfaceAnnots = m.getAnnotations();
                methods.add(new ImmutableMethod(m.getDefiningClass(), m.getName(), m.getParameters(),
                    m.getReturnType(), m.getAccessFlags(), m.getAnnotations(), m.getHiddenApiRestrictions(),
                    buildSaveOrShare(false)));
                replacedSave = true;
            } else if (!m.getName().equals("shareHtml")
                    && !m.getName().equals("openWifiSettings")
                    && !m.getName().equals("copyText")) {
                methods.add(m);
            }
        }
        if (!replacedSave || jsIfaceAnnots == null) {
            throw new IllegalStateException("Could not find Bridge.saveHtml");
        }
        // Add @JavascriptInterface public void shareHtml(String filename, String html)
        methods.add(new ImmutableMethod(
            BRIDGE,
            "shareHtml",
            List.of(
                new ImmutableMethodParameter("Ljava/lang/String;", Set.of(), "filename"),
                new ImmutableMethodParameter("Ljava/lang/String;", Set.of(), "html")
            ),
            "V",
            AccessFlags.PUBLIC.getValue(),
            jsIfaceAnnots,
            Set.of(),
            buildSaveOrShare(true)
        ));
        // Add @JavascriptInterface public void openWifiSettings()
        methods.add(new ImmutableMethod(
            BRIDGE,
            "openWifiSettings",
            List.of(),
            "V",
            AccessFlags.PUBLIC.getValue(),
            jsIfaceAnnots,
            Set.of(),
            buildOpenWifiSettings()
        ));
        // Add @JavascriptInterface public void copyText(String text)
        methods.add(new ImmutableMethod(
            BRIDGE,
            "copyText",
            List.of(new ImmutableMethodParameter("Ljava/lang/String;", Set.of(), "text")),
            "V",
            AccessFlags.PUBLIC.getValue(),
            jsIfaceAnnots,
            Set.of(),
            buildCopyText()
        ));
        return new ImmutableClassDef(cls.getType(), cls.getAccessFlags(), cls.getSuperclass(),
            cls.getInterfaces(), cls.getSourceFile(), cls.getAnnotations(), cls.getFields(), methods);
    }

    private static ClassDef patchChromeClient(ClassDef cls) {
        var methods = new ArrayList<Method>();
        int patched = 0;
        for (Method m : cls.getMethods()) {
            if (m.getName().equals("lambda$onPermissionRequest$0")) {
                if (!AccessFlags.STATIC.isSet(m.getAccessFlags())) {
                    throw new IllegalStateException("Expected lambda$onPermissionRequest$0 to be static");
                }
                methods.add(new ImmutableMethod(m.getDefiningClass(), m.getName(), m.getParameters(),
                    m.getReturnType(), m.getAccessFlags(), m.getAnnotations(), m.getHiddenApiRestrictions(),
                    buildPermissionGuard()));
                patched++;
            } else {
                methods.add(m);
            }
        }
        if (patched != 1) throw new IllegalStateException("MainActivity$3 patch count=" + patched);
        return new ImmutableClassDef(cls.getType(), cls.getAccessFlags(), cls.getSuperclass(),
            cls.getInterfaces(), cls.getSourceFile(), cls.getAnnotations(), cls.getFields(), methods);
    }

    private static ClassDef patchSshLogger(ClassDef cls) {
        var methods = new ArrayList<Method>();
        int patched = 0;
        for (Method m : cls.getMethods()) {
            if (m.getName().equals("isEnabled")) {
                methods.add(new ImmutableMethod(m.getDefiningClass(), m.getName(), m.getParameters(),
                    m.getReturnType(), m.getAccessFlags(), m.getAnnotations(), m.getHiddenApiRestrictions(),
                    buildSshIsEnabled()));
                patched++;
            } else {
                methods.add(m);
            }
        }
        if (patched != 1) throw new IllegalStateException("SshBridge$1 patch count=" + patched);
        return new ImmutableClassDef(cls.getType(), cls.getAccessFlags(), cls.getSuperclass(),
            cls.getInterfaces(), cls.getSourceFile(), cls.getAnnotations(), cls.getFields(), methods);
    }

    public static void main(String[] args) throws Exception {
        // args: <input_v26_dex> <v27_helper_dex> <output_v27_dex>
        var inputDex = DexFileFactory.loadDexFile(args[0], null);
        var helperDex = DexFileFactory.loadDexFile(args[1], null);
        var classes = new ArrayList<ClassDef>();
        int patched = 0;
        for (ClassDef cls : inputDex.getClasses()) {
            switch (cls.getType()) {
                case ACTIVITY -> { classes.add(patchMainActivity(cls)); patched++; }
                case BRIDGE -> { classes.add(patchBridge(cls)); patched++; }
                case CHROME_CLIENT -> { classes.add(patchChromeClient(cls)); patched++; }
                case SSH_LOGGER -> { classes.add(patchSshLogger(cls)); patched++; }
                default -> classes.add(cls);
            }
        }
        if (patched != 4) throw new IllegalStateException("Expected 4 patched classes, got " + patched);
        classes.addAll(helperDex.getClasses());
        DexFileFactory.writeDexFile(args[2], new ImmutableDexFile(inputDex.getOpcodes(), classes));
        System.out.println("DoctorV27Patch OK -> " + args[2] + " (classes=" + classes.size() + ")");
    }
}
