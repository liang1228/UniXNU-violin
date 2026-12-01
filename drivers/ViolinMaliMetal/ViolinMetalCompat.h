// SPDX-License-Identifier: MIT
// Apple Metal 3.1 / 3.2 (iOS 17 / 18) header compatibility declarations when
// cross-compiling NativeBridgeMetalFrontend.mm against iPhoneOS16.5.sdk.
// Keeps source/UniXNU strictly unmodified.
#ifndef VIOLIN_METAL_COMPAT_H
#define VIOLIN_METAL_COMPAT_H

#ifdef __OBJC__
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

#ifndef VIOLIN_MTL_LANG_3_1_DEFINED
#define VIOLIN_MTL_LANG_3_1_DEFINED 1
static const MTLLanguageVersion MTLLanguageVersion3_1 = (MTLLanguageVersion)((3u << 16) + 1u);
#endif

typedef NS_ENUM(NSInteger, MTLMathMode) {
    MTLMathModeSafe = 0,
    MTLMathModeRelaxed = 1,
    MTLMathModeFast = 2,
};

typedef NS_ENUM(NSInteger, MTLMathFloatingPointFunctions) {
    MTLMathFloatingPointFunctionsFast = 0,
    MTLMathFloatingPointFunctionsPrecise = 1,
};

typedef MTLArgumentAccess MTLBindingAccess;

/* iOS 16.5 SDK marked MTLBarrierScopeRenderTargets API_UNAVAILABLE(ios); iOS 17+/27 supports (1 << 2). */
#ifndef MTLBarrierScopeRenderTargets
#define MTLBarrierScopeRenderTargets ((MTLBarrierScope)(1UL << 2))
#endif

@interface NSObject (ViolinMTLSharedEventCompat)
- (BOOL)waitUntilSignaledValue:(uint64_t)value timeoutMS:(uint64_t)milliseconds;
@end
#endif

#endif
