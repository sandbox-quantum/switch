#pragma once

#include "CoreMinimal.h"
#include "Modules/ModuleInterface.h"

class FSwitchBrokerClient;

class FSwitchUnrealBridgeModule : public IModuleInterface
{
public:
    virtual void StartupModule() override;
    virtual void ShutdownModule() override;

    static constexpr const TCHAR* PluginVersion = TEXT("0.1.0");
    static constexpr int32 ProtocolVersion = 1;

private:
    TUniquePtr<FSwitchBrokerClient> BrokerClient;
};
