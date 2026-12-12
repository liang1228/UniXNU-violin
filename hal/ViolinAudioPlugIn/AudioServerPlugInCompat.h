/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * AudioServerPlugInCompat.h — Minimal, ABI-exact Apple CoreAudio AudioServerPlugIn
 *                             C interface definitions layered over iPhoneOS16.5.sdk
 *                             <CoreAudioTypes/CoreAudioBaseTypes.h> and <CoreFoundation/CFPlugInCOM.h>.
 *
 * Strictly matches Apple CoreAudio/AudioHardwareBase.h & CoreAudio/AudioServerPlugIn.h
 * binary layouts for arm64e iPadOS 27.0.1 (24A446) audiomxd / coreaudiod.
 */
#ifndef VIOLIN_AUDIOSERVERPLUGIN_COMPAT_H
#define VIOLIN_AUDIOSERVERPLUGIN_COMPAT_H

#include <CoreAudioTypes/CoreAudioBaseTypes.h>
#include <CoreFoundation/CoreFoundation.h>
#include <CoreFoundation/CFPlugInCOM.h>
#include <sys/types.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef UInt32 AudioObjectID;
typedef UInt32 AudioClassID;
typedef UInt32 AudioObjectPropertySelector;
typedef UInt32 AudioObjectPropertyScope;
typedef UInt32 AudioObjectPropertyElement;

typedef struct AudioObjectPropertyAddress {
    AudioObjectPropertySelector mSelector;
    AudioObjectPropertyScope    mScope;
    AudioObjectPropertyElement  mElement;
} AudioObjectPropertyAddress;

typedef struct AudioStreamRangedDescription {
    AudioStreamBasicDescription mFormat;
    AudioValueRange             mSampleRateRange;
} AudioStreamRangedDescription;

/* CoreAudio Error Codes */
enum {
    kAudioHardwareNoError                   = 0,
    kAudioHardwareNotRunningError           = 'stop',
    kAudioHardwareUnspecifiedError          = 'what',
    kAudioHardwareUnknownPropertyError      = 'who?',
    kAudioHardwareBadPropertySizeError      = '!siz',
    kAudioHardwareIllegalOperationError     = 'nope',
    kAudioHardwareBadObjectError            = '!obj',
    kAudioHardwareBadDeviceError            = '!dev',
    kAudioHardwareUnsupportedOperationError = 'unop',
    kAudioDeviceUnsupportedFormatError      = '!dat'
};

/* Object IDs & Class IDs */
enum {
    kAudioObjectUnknown          = 0,
    kAudioObjectPlugInObject     = 1,
    kAudioObjectClassID          = 'aobj',
    kAudioPlugInClassID          = 'aplg',
    kAudioDeviceClassID          = 'adev',
    kAudioStreamClassID          = 'astr',
    kAudioControlClassID         = 'actl',
    kAudioLevelControlClassID    = 'levl',
    kAudioVolumeControlClassID   = 'vlme'
};

/* Scopes & Elements */
enum {
    kAudioObjectPropertyScopeGlobal = 'glob',
    kAudioObjectPropertyScopeInput  = 'inpt',
    kAudioObjectPropertyScopeOutput = 'outp',
    kAudioObjectPropertyElementMain = 0
};

/* AudioObject Properties */
enum {
    kAudioObjectPropertyBaseClass              = 'bcls',
    kAudioObjectPropertyClass                  = 'clas',
    kAudioObjectPropertyOwner                  = 'stdv',
    kAudioObjectPropertyName                   = 'lnam',
    kAudioObjectPropertyModelName              = 'lmod',
    kAudioObjectPropertyManufacturer           = 'lmak',
    kAudioObjectPropertyElementName            = 'lchn',
    kAudioObjectPropertyOwnedObjects           = 'ownd',
    kAudioObjectPropertyIdentify               = 'iden',
    kAudioObjectPropertySerialNumber           = 'snum',
    kAudioObjectPropertyFirmwareVersion        = 'fwvn',
    kAudioObjectPropertyCustomPropertyInfoList = 'cust',
    kAudioObjectPropertyControlList            = 'ctrl'
};

/* AudioPlugIn Properties */
enum {
    kAudioPlugInPropertyDeviceList           = 'dev#',
    kAudioPlugInPropertyTranslateUIDToDevice = 'uidd',
    kAudioPlugInPropertyBoxList              = 'box#',
    kAudioPlugInPropertyClockDeviceList      = 'clk#',
    kAudioPlugInPropertyResourceBundle       = 'rsrc'
};

/* AudioDevice Properties & Constants */
enum {
    kAudioDevicePropertyConfigurationApplication      = 'capp',
    kAudioDevicePropertyDeviceUID                     = 'uid ',
    kAudioDevicePropertyModelUID                      = 'muid',
    kAudioDevicePropertyTransportType                 = 'tran',
    kAudioDevicePropertyRelatedDevices                = 'akin',
    kAudioDevicePropertyClockDomain                   = 'clkd',
    kAudioDevicePropertyDeviceIsAlive                 = 'livn',
    kAudioDevicePropertyDeviceIsRunning               = 'goin',
    kAudioDevicePropertyDeviceCanBeDefaultDevice      = 'dflt',
    kAudioDevicePropertyDeviceCanBeDefaultSystemDevice= 'sflt',
    kAudioDevicePropertyLatency                       = 'ltnc',
    kAudioDevicePropertyStreams                       = 'stm#',
    kAudioDevicePropertySafetyOffset                  = 'saft',
    kAudioDevicePropertyNominalSampleRate             = 'nsrt',
    kAudioDevicePropertyAvailableNominalSampleRates   = 'nsr#',
    kAudioDevicePropertyIsHidden                      = 'hidn',
    kAudioDevicePropertyPreferredChannelsForStereo    = 'dch2',
    kAudioDevicePropertyPreferredChannelLayout        = 'srnd',
    kAudioDevicePropertyZeroTimeStampPeriod           = 'ring',
    kAudioDevicePropertyClockIsStable                 = 'cstb',
    kAudioDevicePropertyClockAlgorithm                = 'clok',

    kAudioDeviceClockAlgorithmRaw                     = 'raww',
    kAudioDeviceTransportTypeThunderbolt              = 'thun'
};

/* AudioStream Properties & Terminal Types */
enum {
    kAudioStreamPropertyIsActive                = 'sact',
    kAudioStreamPropertyDirection               = 'sdir',
    kAudioStreamPropertyTerminalType            = 'term',
    kAudioStreamPropertyStartingChannel         = 'schn',
    kAudioStreamPropertyLatency                 = 'ltnc',
    kAudioStreamPropertyVirtualFormat           = 'sfmt',
    kAudioStreamPropertyAvailableVirtualFormats = 'sfma',
    kAudioStreamPropertyPhysicalFormat          = 'pft ',
    kAudioStreamPropertyAvailablePhysicalFormats= 'pfta',

    kAudioStreamTerminalTypeSpeaker             = 'spkr',
    kAudioStreamTerminalTypeMicrophone          = 'micr'
};

/* AudioControl / AudioLevelControl Properties */
enum {
    kAudioControlPropertyScope                           = 'cscp',
    kAudioControlPropertyElement                         = 'celm',
    kAudioLevelControlPropertyScalarValue                = 'lcsv',
    kAudioLevelControlPropertyDecibelValue               = 'lcdv',
    kAudioLevelControlPropertyDecibelRange               = 'lcdr',
    kAudioLevelControlPropertyConvertScalarToDecibels    = 'lcsd',
    kAudioLevelControlPropertyConvertDecibelsToScalar    = 'lcds'
};

/* AudioServerPlugIn IO Operations */
enum {
    kAudioServerPlugInIOOperationThread        = 'thrd',
    kAudioServerPlugInIOOperationCycle         = 'cycl',
    kAudioServerPlugInIOOperationReadInput     = 'read',
    kAudioServerPlugInIOOperationConvertInput  = 'cinp',
    kAudioServerPlugInIOOperationProcessInput  = 'pinp',
    kAudioServerPlugInIOOperationProcessOutput = 'pout',
    kAudioServerPlugInIOOperationMixOutput     = 'mixo',
    kAudioServerPlugInIOOperationProcessMix    = 'pmix',
    kAudioServerPlugInIOOperationConvertMix    = 'cmix',
    kAudioServerPlugInIOOperationWriteMix      = 'rite'
};

/* CFPlugIn Type & Driver Interface UUIDs (exact Apple CoreAudio AudioServerPlugIn.h) */
#define kAudioServerPlugInTypeUUID \
    CFUUIDGetConstantUUIDWithBytes(kCFAllocatorSystemDefault, \
        0x44, 0x3A, 0xBA, 0xB8, 0xE7, 0xB3, 0x49, 0x1A, \
        0xB9, 0x85, 0xBE, 0xB9, 0x18, 0x70, 0x30, 0xDB)

#define kAudioServerPlugInDriverInterfaceUUID \
    CFUUIDGetConstantUUIDWithBytes(kCFAllocatorSystemDefault, \
        0xEE, 0xA5, 0x77, 0x3D, 0xCC, 0x43, 0x49, 0xF1, \
        0x8E, 0x00, 0x8F, 0x96, 0xE7, 0xD2, 0x3B, 0x17)

typedef struct AudioServerPlugInClientInfo {
    UInt32      mClientID;
    pid_t       mProcessID;
    Boolean     mIsNativeEndian;
    CFStringRef mBundleID;
} AudioServerPlugInClientInfo;

typedef struct AudioServerPlugInIOCycleInfo {
    UInt64         mIOCycleCounter;
    UInt32         mNominalIOBufferFrameSize;
    AudioTimeStamp mCurrentTime;
    AudioTimeStamp mInputTime;
    AudioTimeStamp mOutputTime;
    Float64        mMainHostTicksPerFrame;
    Float64        mDeviceHostTicksPerFrame;
} AudioServerPlugInIOCycleInfo;

typedef struct AudioServerPlugInHostInterface AudioServerPlugInHostInterface;
typedef const AudioServerPlugInHostInterface *AudioServerPlugInHostRef;

struct AudioServerPlugInHostInterface {
    OSStatus (*PropertiesChanged)(AudioServerPlugInHostRef inHost,
                                  AudioObjectID inObjectID,
                                  UInt32 inNumberAddresses,
                                  const AudioObjectPropertyAddress inAddresses[]);
    OSStatus (*CopyFromStorage)(AudioServerPlugInHostRef inHost,
                                CFStringRef inKey,
                                CFPropertyListRef *outData);
    OSStatus (*WriteToStorage)(AudioServerPlugInHostRef inHost,
                               CFStringRef inKey,
                               CFPropertyListRef inData);
    OSStatus (*DeleteFromStorage)(AudioServerPlugInHostRef inHost,
                                  CFStringRef inKey);
    OSStatus (*RequestDeviceConfigurationChange)(AudioServerPlugInHostRef inHost,
                                                 AudioObjectID inDeviceObjectID,
                                                 UInt64 inChangeAction,
                                                 void *inChangeInfo);
};

typedef struct AudioServerPlugInDriverInterface AudioServerPlugInDriverInterface;
typedef AudioServerPlugInDriverInterface **AudioServerPlugInDriverRef;

struct AudioServerPlugInDriverInterface {
    void    *_reserved;
    HRESULT (*QueryInterface)(void *inDriver, REFIID inUUID, LPVOID *outInterface);
    ULONG   (*AddRef)(void *inDriver);
    ULONG   (*Release)(void *inDriver);
    OSStatus (*Initialize)(AudioServerPlugInDriverRef inDriver, AudioServerPlugInHostRef inHost);
    OSStatus (*CreateDevice)(AudioServerPlugInDriverRef inDriver, CFDictionaryRef inDescription,
                             const AudioServerPlugInClientInfo *inClientInfo, AudioObjectID *outDeviceObjectID);
    OSStatus (*DestroyDevice)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID);
    OSStatus (*AddDeviceClient)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                const AudioServerPlugInClientInfo *inClientInfo);
    OSStatus (*RemoveDeviceClient)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                   const AudioServerPlugInClientInfo *inClientInfo);
    OSStatus (*PerformDeviceConfigurationChange)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                                 UInt64 inChangeAction, void *inChangeInfo);
    OSStatus (*AbortDeviceConfigurationChange)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                               UInt64 inChangeAction, void *inChangeInfo);
    Boolean  (*HasProperty)(AudioServerPlugInDriverRef inDriver, AudioObjectID inObjectID,
                            pid_t inClientProcessID, const AudioObjectPropertyAddress *inAddress);
    OSStatus (*IsPropertySettable)(AudioServerPlugInDriverRef inDriver, AudioObjectID inObjectID,
                                   pid_t inClientProcessID, const AudioObjectPropertyAddress *inAddress,
                                   Boolean *outIsSettable);
    OSStatus (*GetPropertyDataSize)(AudioServerPlugInDriverRef inDriver, AudioObjectID inObjectID,
                                    pid_t inClientProcessID, const AudioObjectPropertyAddress *inAddress,
                                    UInt32 inQualifierDataSize, const void *inQualifierData, UInt32 *outDataSize);
    OSStatus (*GetPropertyData)(AudioServerPlugInDriverRef inDriver, AudioObjectID inObjectID,
                                pid_t inClientProcessID, const AudioObjectPropertyAddress *inAddress,
                                UInt32 inQualifierDataSize, const void *inQualifierData,
                                UInt32 inDataSize, UInt32 *outDataSize, void *outData);
    OSStatus (*SetPropertyData)(AudioServerPlugInDriverRef inDriver, AudioObjectID inObjectID,
                                pid_t inClientProcessID, const AudioObjectPropertyAddress *inAddress,
                                UInt32 inQualifierDataSize, const void *inQualifierData,
                                UInt32 inDataSize, const void *inData);
    OSStatus (*StartIO)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID, UInt32 inClientID);
    OSStatus (*StopIO)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID, UInt32 inClientID);
    OSStatus (*GetZeroTimeStamp)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                 UInt32 inClientID, Float64 *outSampleTime, UInt64 *outHostTime, UInt64 *outSeed);
    OSStatus (*WillDoIOOperation)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                  UInt32 inClientID, UInt32 inOperationID, Boolean *outWillDo,
                                  Boolean *outWillDoInPlace);
    OSStatus (*BeginIOOperation)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                                 UInt32 inClientID, UInt32 inOperationID, UInt32 inIOBufferFrameSize,
                                 const AudioServerPlugInIOCycleInfo *inIOCycleInfo);
    OSStatus (*DoIOOperation)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                              AudioObjectID inStreamObjectID, UInt32 inClientID, UInt32 inOperationID,
                              UInt32 inIOBufferFrameSize, const AudioServerPlugInIOCycleInfo *inIOCycleInfo,
                              void *ioMainBuffer, void *ioSecondaryBuffer);
    OSStatus (*EndIOOperation)(AudioServerPlugInDriverRef inDriver, AudioObjectID inDeviceObjectID,
                               UInt32 inClientID, UInt32 inOperationID, UInt32 inIOBufferFrameSize,
                               const AudioServerPlugInIOCycleInfo *inIOCycleInfo);
};

_Static_assert(sizeof(AudioObjectPropertyAddress) == 12u, "AudioObjectPropertyAddress ABI size");
_Static_assert(sizeof(AudioServerPlugInDriverInterface) == 23u * sizeof(void *), "DriverInterface vtable slot count");
_Static_assert(sizeof(AudioServerPlugInHostInterface) == 5u * sizeof(void *), "HostInterface vtable slot count");

#ifdef __cplusplus
}
#endif

#endif /* VIOLIN_AUDIOSERVERPLUGIN_COMPAT_H */
