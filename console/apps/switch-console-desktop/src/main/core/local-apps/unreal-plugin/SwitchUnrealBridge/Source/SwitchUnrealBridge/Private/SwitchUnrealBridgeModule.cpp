#include "SwitchUnrealBridgeModule.h"
#include "SwitchBrokerClient.h"
#include "Modules/ModuleManager.h"

DEFINE_LOG_CATEGORY_STATIC(LogSwitchUnrealBridge, Log, All);

void FSwitchUnrealBridgeModule::StartupModule()
{
    if (!GIsEditor)
    {
        return;
    }

    UE_LOG(LogSwitchUnrealBridge, Log, TEXT("Starting SwitchUnrealBridge v%s"), PluginVersion);
    BrokerClient = MakeUnique<FSwitchBrokerClient>();
    BrokerClient->Start();
}

void FSwitchUnrealBridgeModule::ShutdownModule()
{
    if (BrokerClient.IsValid())
    {
        BrokerClient->Stop();
        BrokerClient.Reset();
    }
}

IMPLEMENT_MODULE(FSwitchUnrealBridgeModule, SwitchUnrealBridge)
