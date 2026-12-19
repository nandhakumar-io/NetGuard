export interface DeviceModelOption {
  value: string;
  label: string;
  platform: string;
  osPlaceholder?: string;
  stackAwareCapable?: boolean;
  defaultSsh?: boolean;
  defaultSnmp?: boolean;
  defaultNetconf?: boolean;
  netconfSupported?: boolean;
  netconfUseLock?: boolean;
  defaultRestconf?: boolean;
  restconfSupported?: boolean;
  restconfLabel?: string;
  restconfPlaceholder?: string;
  cloudManaged?: boolean;
  cloudProvider?: string;
  defaultApiEndpoint?: string;
  ssmSupported?: boolean;
  defaultSsm?: boolean;
  hidePhysicalLocation?: boolean;
  roleSuggestions?: string[];
  hostnamePlaceholder?: string;
}

export interface VendorCatalogConfig {
  supportedTypes: string[];
  defaultType: string;
  modelsByType: Record<string, DeviceModelOption[]>;
  platforms: string[];
}

export const VENDOR_CATALOG: Record<string, VendorCatalogConfig> = {
  cisco: {
    supportedTypes: ["switch", "router", "firewall", "ap", "other"],
    defaultType: "switch",
    platforms: ["IOS-XE", "IOS", "NX-OS", "IOS-XR", "ASA", "FTD", "C9800"],
    modelsByType: {
      switch: [
        {
          value: "Catalyst 9300",
          label: "Catalyst 9300 (IOS-XE)",
          platform: "IOS-XE",
          osPlaceholder: "e.g. 17.9.4a",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable RESTCONF (IOS-XE)",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["access", "distribution", "core"],
          hostnamePlaceholder: "e.g. ACC-SW-01",
        },
        {
          value: "Catalyst 9200",
          label: "Catalyst 9200 (IOS-XE)",
          platform: "IOS-XE",
          osPlaceholder: "e.g. 17.9.4a",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable RESTCONF (IOS-XE)",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["access"],
          hostnamePlaceholder: "e.g. ACC-SW-02",
        },
        {
          value: "Catalyst 9500",
          label: "Catalyst 9500 (IOS-XE)",
          platform: "IOS-XE",
          osPlaceholder: "e.g. 17.9.4a",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable RESTCONF (IOS-XE)",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["core", "distribution"],
          hostnamePlaceholder: "e.g. CORE-SW-01",
        },
        {
          value: "Catalyst 2960",
          label: "Catalyst 2960 / 3750 (Classic IOS)",
          platform: "IOS",
          osPlaceholder: "e.g. 15.2(7)E8",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["access"],
          hostnamePlaceholder: "e.g. SW-2960-01",
        },
        {
          value: "Nexus 9000",
          label: "Nexus 9000 / N9K (NX-OS)",
          platform: "NX-OS",
          osPlaceholder: "e.g. 10.3(4a)",
          stackAwareCapable: false,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable NX-API / RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/ins",
          roleSuggestions: ["spine", "leaf", "core", "distribution"],
          hostnamePlaceholder: "e.g. DC-LEAF-01",
        },
      ],
      router: [
        {
          value: "ISR 4000",
          label: "ISR 4000 Series (IOS-XE)",
          platform: "IOS-XE",
          osPlaceholder: "e.g. 17.9.4a",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable RESTCONF (IOS-XE)",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["wan-edge", "branch-router", "core"],
          hostnamePlaceholder: "e.g. WAN-RTR-01",
        },
        {
          value: "Catalyst 8000V",
          label: "Catalyst 8000V / CSR1000V (IOS-XE)",
          platform: "IOS-XE",
          osPlaceholder: "e.g. 17.12.2",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable RESTCONF (IOS-XE)",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["wan-edge", "cloud-router"],
          hostnamePlaceholder: "e.g. C8000V-EDGE-01",
        },
        {
          value: "ASR 9000",
          label: "ASR 9000 / NCS (IOS-XR)",
          platform: "IOS-XR",
          osPlaceholder: "e.g. 7.9.2",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable OpenConfig / RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["core", "pe-router", "wan-edge"],
          hostnamePlaceholder: "e.g. CORE-PE-01",
        },
        {
          value: "IOSv",
          label: "IOSv / Classic IOS Router",
          platform: "IOS",
          osPlaceholder: "e.g. 15.9(3)M6",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["wan-edge", "core"],
          hostnamePlaceholder: "e.g. RTR-01",
        },
      ],
      firewall: [
        {
          value: "ASA 5500-X",
          label: "ASA 5500-X / ASAv (ASA)",
          platform: "ASA",
          osPlaceholder: "e.g. 9.18(4)",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["edge-firewall", "dmz-firewall"],
          hostnamePlaceholder: "e.g. EDGE-ASA-01",
        },
        {
          value: "Firepower FTD",
          label: "Firepower 1000/2100/4100 (FTD)",
          platform: "FTD",
          osPlaceholder: "e.g. 7.4.1",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: true,
          restconfLabel: "Enable FTD REST API",
          restconfPlaceholder: "https://10.0.0.1/api/fdm/latest",
          roleSuggestions: ["edge-firewall"],
          hostnamePlaceholder: "e.g. EDGE-FTD-01",
        },
      ],
      ap: [
        {
          value: "Catalyst 9800 WLC",
          label: "Catalyst 9800 Wireless Controller (IOS-XE)",
          platform: "C9800",
          osPlaceholder: "e.g. 17.9.4a",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable RESTCONF (IOS-XE)",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["wireless-controller"],
          hostnamePlaceholder: "e.g. WLC-C9800-01",
        },
      ],
    },
  },
  juniper: {
    supportedTypes: ["switch", "router", "firewall", "other"],
    defaultType: "switch",
    platforms: ["Junos", "Junos EVO"],
    modelsByType: {
      switch: [
        {
          value: "EX2300",
          label: "EX2300 / EX3400 (Junos)",
          platform: "Junos",
          osPlaceholder: "e.g. 21.4R3-S5",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable Junos REST API",
          restconfPlaceholder: "https://10.0.0.1:3443/rpc",
          roleSuggestions: ["access", "distribution"],
          hostnamePlaceholder: "e.g. JUN-EX3400-01",
        },
        {
          value: "EX4300",
          label: "EX4300 / EX4400 (Junos)",
          platform: "Junos",
          osPlaceholder: "e.g. 22.4R3",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable Junos REST API",
          restconfPlaceholder: "https://10.0.0.1:3443/rpc",
          roleSuggestions: ["access", "distribution", "core"],
          hostnamePlaceholder: "e.g. JUN-EX4400-01",
        },
        {
          value: "QFX5120",
          label: "QFX5120 / QFX5220 (Junos / EVO)",
          platform: "Junos EVO",
          osPlaceholder: "e.g. 23.2R1-EVO",
          stackAwareCapable: false,
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable OpenConfig / RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["spine", "leaf", "core"],
          hostnamePlaceholder: "e.g. DC-QFX-01",
        },
      ],
      router: [
        {
          value: "MX204",
          label: "MX204 / MX480 (Junos)",
          platform: "Junos",
          osPlaceholder: "e.g. 22.4R3",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable Junos REST API",
          restconfPlaceholder: "https://10.0.0.1:3443/rpc",
          roleSuggestions: ["wan-edge", "core", "pe-router"],
          hostnamePlaceholder: "e.g. EDGE-MX204-01",
        },
        {
          value: "PTX1000",
          label: "PTX1000 / ACX7100 (Junos EVO)",
          platform: "Junos EVO",
          osPlaceholder: "e.g. 23.2R1-EVO",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: true,
          restconfLabel: "Enable OpenConfig / RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/restconf",
          roleSuggestions: ["core", "spine"],
          hostnamePlaceholder: "e.g. CORE-PTX-01",
        },
      ],
      firewall: [
        {
          value: "SRX300",
          label: "SRX300 / SRX1500 / vSRX (Junos)",
          platform: "Junos",
          osPlaceholder: "e.g. 22.4R3",
          defaultSsh: true,
          defaultSnmp: true,
          defaultNetconf: true,
          netconfSupported: true,
          netconfUseLock: true,
          restconfSupported: false,
          roleSuggestions: ["edge-firewall", "branch-firewall"],
          hostnamePlaceholder: "e.g. FW-SRX-01",
        },
      ],
    },
  },
  arista: {
    supportedTypes: ["switch", "router", "other"],
    defaultType: "switch",
    platforms: ["EOS"],
    modelsByType: {
      switch: [
        {
          value: "7050X3",
          label: "7050X3 / 720XP (EOS)",
          platform: "EOS",
          osPlaceholder: "e.g. 4.31.2F",
          stackAwareCapable: false,
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: true,
          netconfUseLock: false,
          restconfSupported: true,
          restconfLabel: "Enable eAPI / OpenConfig RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/command-api",
          roleSuggestions: ["leaf", "access", "distribution"],
          hostnamePlaceholder: "e.g. DC-LEAF-7050-01",
        },
        {
          value: "7280R3",
          label: "7280R3 / 7500R3 (EOS)",
          platform: "EOS",
          osPlaceholder: "e.g. 4.31.2F",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: true,
          netconfUseLock: false,
          restconfSupported: true,
          restconfLabel: "Enable eAPI / OpenConfig RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/command-api",
          roleSuggestions: ["spine", "core"],
          hostnamePlaceholder: "e.g. DC-SPINE-01",
        },
      ],
      router: [
        {
          value: "7280R3-PE",
          label: "7280R3 / cEOS Edge Router (EOS)",
          platform: "EOS",
          osPlaceholder: "e.g. 4.31.2F",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: true,
          netconfUseLock: false,
          restconfSupported: true,
          restconfLabel: "Enable eAPI / RESTCONF",
          restconfPlaceholder: "https://10.0.0.1/command-api",
          roleSuggestions: ["wan-edge", "core"],
          hostnamePlaceholder: "e.g. WAN-EOS-01",
        },
      ],
    },
  },
  aruba: {
    supportedTypes: ["switch", "ap", "other"],
    defaultType: "switch",
    platforms: ["AOS-CX", "ArubaOS"],
    modelsByType: {
      switch: [
        {
          value: "CX 6300",
          label: "Aruba CX 6200 / 6300 / 8325 (AOS-CX)",
          platform: "AOS-CX",
          osPlaceholder: "e.g. 10.12.1010",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          defaultRestconf: true,
          restconfSupported: true,
          restconfLabel: "Enable AOS-CX REST API",
          restconfPlaceholder: "https://10.0.0.1/rest/v10.04",
          roleSuggestions: ["access", "distribution", "core"],
          hostnamePlaceholder: "e.g. ARUBA-CX-01",
        },
        {
          value: "2930F",
          label: "Aruba 2930F / 3810M (ArubaOS-Switch)",
          platform: "ArubaOS",
          osPlaceholder: "e.g. WC.16.11",
          stackAwareCapable: true,
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["access"],
          hostnamePlaceholder: "e.g. ARUBA-2930-01",
        },
      ],
    },
  },
  paloalto: {
    supportedTypes: ["firewall", "other"],
    defaultType: "firewall",
    platforms: ["PAN-OS"],
    modelsByType: {
      firewall: [
        {
          value: "PA-440",
          label: "PA-440 / PA-850 (PAN-OS)",
          platform: "PAN-OS",
          osPlaceholder: "e.g. 11.1.2",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          defaultRestconf: true,
          restconfSupported: true,
          restconfLabel: "Enable PAN-OS XML / REST API",
          restconfPlaceholder: "https://10.0.0.1/restapi/v11.0",
          roleSuggestions: ["edge-firewall", "branch-firewall"],
          hostnamePlaceholder: "e.g. PA-EDGE-01",
        },
        {
          value: "PA-3220",
          label: "PA-3220 / PA-5220 / VM-Series (PAN-OS)",
          platform: "PAN-OS",
          osPlaceholder: "e.g. 11.1.2",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          defaultRestconf: true,
          restconfSupported: true,
          restconfLabel: "Enable PAN-OS XML / REST API",
          restconfPlaceholder: "https://10.0.0.1/restapi/v11.0",
          roleSuggestions: ["edge-firewall", "dc-firewall"],
          hostnamePlaceholder: "e.g. PA-DC-01",
        },
      ],
    },
  },
  fortinet: {
    supportedTypes: ["firewall", "switch", "other"],
    defaultType: "firewall",
    platforms: ["FortiOS"],
    modelsByType: {
      firewall: [
        {
          value: "FortiGate 100F",
          label: "FortiGate 60F / 100F / 200F (FortiOS)",
          platform: "FortiOS",
          osPlaceholder: "e.g. 7.4.3",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          defaultRestconf: true,
          restconfSupported: true,
          restconfLabel: "Enable FortiOS REST API",
          restconfPlaceholder: "https://10.0.0.1/api/v2",
          roleSuggestions: ["edge-firewall", "branch-firewall"],
          hostnamePlaceholder: "e.g. FGT-EDGE-01",
        },
        {
          value: "FortiGate 600F",
          label: "FortiGate 600F / VM (FortiOS)",
          platform: "FortiOS",
          osPlaceholder: "e.g. 7.4.3",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          defaultRestconf: true,
          restconfSupported: true,
          restconfLabel: "Enable FortiOS REST API",
          restconfPlaceholder: "https://10.0.0.1/api/v2",
          roleSuggestions: ["edge-firewall", "dc-firewall"],
          hostnamePlaceholder: "e.g. FGT-DC-01",
        },
      ],
      switch: [
        {
          value: "FortiSwitch",
          label: "FortiSwitch Series",
          platform: "FortiOS",
          osPlaceholder: "e.g. 7.4.2",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["access"],
          hostnamePlaceholder: "e.g. FSW-ACC-01",
        },
      ],
    },
  },
  meraki: {
    supportedTypes: ["switch", "firewall", "ap", "other"],
    defaultType: "switch",
    platforms: ["Meraki"],
    modelsByType: {
      switch: [
        {
          value: "MS225",
          label: "Meraki MS120 / MS225 / MS350 Switch",
          platform: "Meraki",
          osPlaceholder: "e.g. MS 16.5",
          defaultSsh: false,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "meraki",
          defaultApiEndpoint: "https://api.meraki.com/api/v1",
          roleSuggestions: ["access", "distribution"],
          hostnamePlaceholder: "e.g. MERAKI-MS225-01",
        },
      ],
      firewall: [
        {
          value: "MX85",
          label: "Meraki MX68 / MX85 / MX250 Security Appliance",
          platform: "Meraki",
          osPlaceholder: "e.g. MX 18.107",
          defaultSsh: false,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "meraki",
          defaultApiEndpoint: "https://api.meraki.com/api/v1",
          roleSuggestions: ["edge-firewall", "wan-edge"],
          hostnamePlaceholder: "e.g. MERAKI-MX85-HQ",
        },
      ],
      ap: [
        {
          value: "MR46",
          label: "Meraki MR36 / MR46 / MR56 Wireless AP",
          platform: "Meraki",
          osPlaceholder: "e.g. MR 30.5",
          defaultSsh: false,
          defaultSnmp: false,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "meraki",
          defaultApiEndpoint: "https://api.meraki.com/api/v1",
          roleSuggestions: ["wireless-ap"],
          hostnamePlaceholder: "e.g. MERAKI-MR46-FL1",
        },
      ],
    },
  },
  mist: {
    supportedTypes: ["switch", "ap", "router", "other"],
    defaultType: "switch",
    platforms: ["Mist"],
    modelsByType: {
      switch: [
        {
          value: "EX4100-Mist",
          label: "Mist-Managed EX4100 / EX4400 Switch",
          platform: "Mist",
          osPlaceholder: "e.g. 22.4R3",
          defaultSsh: false,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "mist",
          defaultApiEndpoint: "https://api.mist.com/api/v1",
          roleSuggestions: ["access", "distribution"],
          hostnamePlaceholder: "e.g. MIST-EX-01",
        },
      ],
      ap: [
        {
          value: "Mist AP45",
          label: "Juniper Mist AP32 / AP43 / AP45",
          platform: "Mist",
          osPlaceholder: "e.g. 0.14.29",
          defaultSsh: false,
          defaultSnmp: false,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "mist",
          defaultApiEndpoint: "https://api.mist.com/api/v1",
          roleSuggestions: ["wireless-ap"],
          hostnamePlaceholder: "e.g. MIST-AP45-01",
        },
      ],
      router: [
        {
          value: "SSR130",
          label: "Juniper Mist SSR120 / SSR130 WAN Edge",
          platform: "Mist",
          osPlaceholder: "e.g. 6.2.1",
          defaultSsh: false,
          defaultSnmp: false,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "mist",
          defaultApiEndpoint: "https://api.mist.com/api/v1",
          roleSuggestions: ["wan-edge"],
          hostnamePlaceholder: "e.g. MIST-SSR-01",
        },
      ],
    },
  },
  aws: {
    supportedTypes: ["router", "firewall", "server", "other"],
    defaultType: "router",
    platforms: ["AWS"],
    modelsByType: {
      router: [
        {
          value: "Transit Gateway",
          label: "AWS Transit Gateway / VPC Router",
          platform: "AWS",
          osPlaceholder: "Managed AWS",
          defaultSsh: false,
          defaultSnmp: false,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "aws",
          ssmSupported: false,
          hidePhysicalLocation: true,
          roleSuggestions: ["wan-edge", "core"],
          hostnamePlaceholder: "e.g. AWS-TGW-USEAST1",
        },
      ],
      firewall: [
        {
          value: "AWS Network Firewall",
          label: "AWS Network Firewall",
          platform: "AWS",
          osPlaceholder: "Managed AWS",
          defaultSsh: false,
          defaultSnmp: false,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "aws",
          ssmSupported: false,
          hidePhysicalLocation: true,
          roleSuggestions: ["edge-firewall"],
          hostnamePlaceholder: "e.g. AWS-NFW-PROD",
        },
      ],
      server: [
        {
          value: "EC2 SSM Node",
          label: "AWS EC2 Network Appliance / Host (SSM)",
          platform: "AWS",
          osPlaceholder: "e.g. Amazon Linux 2023",
          defaultSsh: false,
          defaultSnmp: false,
          netconfSupported: false,
          restconfSupported: false,
          cloudManaged: true,
          cloudProvider: "aws",
          ssmSupported: true,
          defaultSsm: true,
          hidePhysicalLocation: true,
          roleSuggestions: ["bastion", "proxy", "server"],
          hostnamePlaceholder: "e.g. EC2-NET-01",
        },
      ],
    },
  },
  ubiquiti: {
    supportedTypes: ["switch", "router", "firewall", "ap", "nvr", "other"],
    defaultType: "switch",
    platforms: ["UniFi", "EdgeOS"],
    modelsByType: {
      switch: [
        {
          value: "UniFi USW-Pro",
          label: "UniFi Pro / Enterprise Switch",
          platform: "UniFi",
          osPlaceholder: "e.g. 7.0.50",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["access"],
          hostnamePlaceholder: "e.g. USW-PRO-01",
        },
      ],
      router: [
        {
          value: "EdgeRouter",
          label: "EdgeRouter / UDM-Pro",
          platform: "EdgeOS",
          osPlaceholder: "e.g. 2.0.9",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["wan-edge"],
          hostnamePlaceholder: "e.g. UBNT-RTR-01",
        },
      ],
      firewall: [
        {
          value: "UDM-Pro",
          label: "UniFi Dream Machine Pro / SE",
          platform: "UniFi",
          osPlaceholder: "e.g. 3.2.12",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["edge-firewall"],
          hostnamePlaceholder: "e.g. UDM-PRO-01",
        },
      ],
      nvr: [
        {
          value: "UNVR",
          label: "UniFi Protect NVR / UNVR-Pro",
          platform: "UniFi",
          osPlaceholder: "e.g. 3.2.12",
          defaultSsh: false,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["nvr"],
          hostnamePlaceholder: "e.g. UNVR-BLDG1",
        },
      ],
    },
  },
  tplink: {
    supportedTypes: ["switch", "router", "ap", "other"],
    defaultType: "switch",
    platforms: ["Omada"],
    modelsByType: {
      switch: [
        {
          value: "TL-SG3428",
          label: "TP-Link Omada JetStream Switch",
          platform: "Omada",
          osPlaceholder: "e.g. 1.20.4",
          defaultSsh: false,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["access"],
          hostnamePlaceholder: "e.g. TPL-SW-01",
        },
      ],
      router: [
        {
          value: "ER7206",
          label: "TP-Link Omada VPN Router",
          platform: "Omada",
          osPlaceholder: "e.g. 1.4.1",
          defaultSsh: false,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["wan-edge"],
          hostnamePlaceholder: "e.g. TPL-GW-01",
        },
      ],
    },
  },
  linux: {
    supportedTypes: ["server", "router", "firewall", "other"],
    defaultType: "server",
    platforms: ["Linux", "FRRouting", "VyOS"],
    modelsByType: {
      server: [
        {
          value: "Linux Host",
          label: "Ubuntu / RHEL / Debian Host",
          platform: "Linux",
          osPlaceholder: "e.g. Ubuntu 24.04",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          ssmSupported: true,
          roleSuggestions: ["server", "bastion", "syslog"],
          hostnamePlaceholder: "e.g. SRV-NET-01",
        },
      ],
      router: [
        {
          value: "FRRouting / VyOS",
          label: "Linux FRRouting / VyOS Router",
          platform: "FRRouting",
          osPlaceholder: "e.g. FRR 9.1 / VyOS 1.4",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          ssmSupported: true,
          roleSuggestions: ["core", "wan-edge"],
          hostnamePlaceholder: "e.g. VYOS-RTR-01",
        },
      ],
      firewall: [
        {
          value: "Linux nftables / pfSense",
          label: "Linux Firewall Appliance",
          platform: "Linux",
          osPlaceholder: "e.g. 24.04",
          defaultSsh: true,
          defaultSnmp: true,
          netconfSupported: false,
          restconfSupported: false,
          roleSuggestions: ["edge-firewall"],
          hostnamePlaceholder: "e.g. LNX-FW-01",
        },
      ],
    },
  },
};

export interface EffectiveFormCapabilities {
  modelOptions: DeviceModelOption[];
  selectedModelConfig: DeviceModelOption | null;
  platforms: string[];
  showPhysicalLocation: boolean;
  showSsh: boolean;
  sshRequired: boolean;
  showSnmp: boolean;
  showStackAware: boolean;
  showNetconf: boolean;
  showRestconf: boolean;
  restconfLabel: string;
  restconfPlaceholder: string;
  showCloudApi: boolean;
  showSsm: boolean;
  cloudManaged: boolean;
  hostnamePlaceholder: string;
  ipPlaceholder: string;
  ipRequired: boolean;
  osPlaceholder: string;
  roleSuggestions: string[];
  cloudLabels: {
    providerPlaceholder: string;
    regionPlaceholder: string;
    resourcePlaceholder: string;
    accountPlaceholder: string;
    endpointPlaceholder: string;
  };
}

export function getEffectiveCapabilities(
  vendor: string,
  deviceType: string,
  platform: string,
  model: string,
  showAllAdvanced = false
): EffectiveFormCapabilities {
  const v = (vendor || "cisco").toLowerCase();
  const t = (deviceType || "").toLowerCase();
  const catalog = VENDOR_CATALOG[v] || VENDOR_CATALOG.cisco;
  const modelOptions = catalog.modelsByType[t] || [];
  const matchedModel =
    modelOptions.find((m) => m.value.toLowerCase() === (model || "").toLowerCase()) ||
    modelOptions[0] ||
    null;

  const isCloudVendor = v === "aws" || v === "meraki" || v === "mist";
  const isNvr = t === "nvr";
  const isSwitch = t === "switch";
  const isSshOptionalVendor = v === "tplink" || isCloudVendor || isNvr;

  const normalizedPlatform = (platform || matchedModel?.platform || "").toLowerCase();
  const netconfCapable =
    !isCloudVendor &&
    !isNvr &&
    v !== "tplink" &&
    v !== "paloalto" &&
    v !== "fortinet" &&
    normalizedPlatform !== "ios" &&
    normalizedPlatform !== "asa" &&
    normalizedPlatform !== "ftd";

  const restconfCapable =
    !isCloudVendor &&
    !isNvr &&
    v !== "tplink" &&
    normalizedPlatform !== "ios" &&
    normalizedPlatform !== "asa";

  const stackCapable =
    isSwitch &&
    !isCloudVendor &&
    (v === "cisco" || v === "juniper" || v === "aruba") &&
    normalizedPlatform !== "nx-os";

  const cloudLabels =
    v === "meraki"
      ? {
          providerPlaceholder: "Cloud Provider (meraki)",
          regionPlaceholder: "Meraki Region (optional)",
          resourcePlaceholder: "Device Serial (e.g. Q2XX-XXXX-XXXX)",
          accountPlaceholder: "Meraki Org / Network ID (e.g. L_...)",
          endpointPlaceholder: "https://api.meraki.com/api/v1",
        }
      : v === "mist"
      ? {
          providerPlaceholder: "Cloud Provider (mist)",
          regionPlaceholder: "Mist Cloud (e.g. api.mist.com / eu)",
          resourcePlaceholder: "Mist Device ID / MAC",
          accountPlaceholder: "Mist Org / Site UUID",
          endpointPlaceholder: "https://api.mist.com/api/v1",
        }
      : {
          providerPlaceholder: "Cloud Provider (aws)",
          regionPlaceholder: "AWS Region (e.g. us-east-1)",
          resourcePlaceholder: "AWS Resource ID (vpc-..., tgw-..., i-...)",
          accountPlaceholder: "AWS Account ID (12 digits)",
          endpointPlaceholder: "Custom VPC / LocalStack Endpoint (optional)",
        };

  return {
    modelOptions,
    selectedModelConfig: matchedModel,
    platforms: catalog.platforms,
    showPhysicalLocation: showAllAdvanced || !(v === "aws" && matchedModel?.hidePhysicalLocation !== false),
    showSsh: showAllAdvanced || (!isCloudVendor && v !== "tplink" && !isNvr),
    sshRequired: !isSshOptionalVendor,
    showSnmp: showAllAdvanced || v !== "aws",
    showStackAware: showAllAdvanced || stackCapable,
    showNetconf: showAllAdvanced || (matchedModel ? !!matchedModel.netconfSupported : netconfCapable),
    showRestconf: showAllAdvanced || (matchedModel ? !!matchedModel.restconfSupported : restconfCapable),
    restconfLabel: matchedModel?.restconfLabel || "Enable RESTCONF",
    restconfPlaceholder: matchedModel?.restconfPlaceholder || "RESTCONF URL (e.g. https://10.0.0.1/restconf)",
    showCloudApi: showAllAdvanced || isCloudVendor || !!matchedModel?.cloudManaged,
    showSsm: showAllAdvanced || v === "aws" || v === "linux",
    cloudManaged: isCloudVendor || !!matchedModel?.cloudManaged,
    hostnamePlaceholder:
      matchedModel?.hostnamePlaceholder ||
      (t === "firewall"
        ? "e.g. EDGE-FW-01"
        : t === "switch"
        ? "e.g. CORE-SW-01"
        : t === "server"
        ? "e.g. SRV-01"
        : t === "nvr"
        ? "e.g. NVR-01"
        : "Hostname (e.g. RTR-01)"),
    ipPlaceholder:
      v === "aws"
        ? "Private / Management IP (or 0.0.0.0 for VPC/TGW)"
        : v === "meraki" || v === "mist"
        ? "LAN / WAN IP (or 0.0.0.0 if cloud-only)"
        : "Management IP Address (e.g. 10.0.1.1)",
    ipRequired: v !== "aws",
    osPlaceholder: matchedModel?.osPlaceholder || "OS Version (optional)",
    roleSuggestions:
      matchedModel?.roleSuggestions || ["core", "distribution", "access", "edge-firewall", "wan-edge"],
    cloudLabels,
  };
}
