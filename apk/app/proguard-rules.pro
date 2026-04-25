# Project specific ProGuard rules.
# By default, the flags in this file are appended to flags specified
# in proguard-android-optimize.txt that ships with the Android SDK.

# kotlinx.serialization
-keepattributes *Annotation*, InnerClasses
-dontnote kotlinx.serialization.AnnotationsKt

-keepclassmembers class kotlinx.serialization.json.** {
    *** Companion;
}
-keepclasseswithmembers class kotlinx.serialization.json.** {
    kotlinx.serialization.KSerializer serializer(...);
}

# Keep all @Serializable classes & their generated serializers
-keep,includedescriptorclasses class com.yanxu.wxbot.bridge.**$$serializer { *; }
-keepclassmembers class com.yanxu.wxbot.bridge.** {
    *** Companion;
}
-keepclasseswithmembers class com.yanxu.wxbot.bridge.** {
    kotlinx.serialization.KSerializer serializer(...);
}

# OkHttp
-dontwarn okhttp3.internal.platform.**
-dontwarn org.conscrypt.**
-dontwarn org.bouncycastle.**
-dontwarn org.openjsse.**

# Keep services so manifest references resolve after R8.
-keep class com.yanxu.wxbot.bridge.svc.NotifyService { *; }
-keep class com.yanxu.wxbot.bridge.svc.BridgeService { *; }
