/*  The Clipboard Project - Cut, copy, and paste anything, anytime, anywhere, all from the terminal.
    Copyright (C) 2023 Jackson Huff and other contributors on GitHub.com
    SPDX-License-Identifier: GPL-3.0-or-later
    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <https://www.gnu.org/licenses/>.*/
#include "data_control.hpp"

#include "exception.hpp"
#include "fd.hpp"
#include "objects/display.hpp"

#include "clipboard/x11wl/mime.hpp"
#include <ext-data-control-v1.hpp>
#include <wayland-client.h>
#include <wlr-data-control-unstable-v1.hpp>

#include <algorithm>
#include <csignal>
#include <cstring>
#include <exception>
#include <istream>
#include <map>
#include <memory>
#include <set>
#include <string_view>
#include <unistd.h>
#include <vector>

namespace WaylandDataControl {

enum class Protocol {
    Ext,
    Wlr,
};

struct Globals {
    std::uint32_t seatName {};
    std::uint32_t seatVersion {};
    std::uint32_t extManagerName {};
    std::uint32_t wlrManagerName {};
};

static void onGlobal(void* data, wl_registry*, std::uint32_t name, const char* interface, std::uint32_t version) {
    auto& globals = *static_cast<Globals*>(data);
    if (std::strcmp(interface, wl_seat_interface.name) == 0 && globals.seatName == 0) {
        globals.seatName = name;
        globals.seatVersion = version;
    } else if (std::strcmp(interface, ext_data_control_manager_v1_interface.name) == 0) {
        globals.extManagerName = name;
    } else if (std::strcmp(interface, zwlr_data_control_manager_v1_interface.name) == 0) {
        globals.wlrManagerName = name;
    }
}

static void onGlobalRemove(void*, wl_registry*, std::uint32_t) {}

class RegistryConnection {
    WlDisplay m_display;
    wl_registry* m_registry {};
    Globals m_globals;

    static constexpr wl_registry_listener listener {
            .global = &onGlobal,
            .global_remove = &onGlobalRemove,
    };

public:
    RegistryConnection() : m_display {} {
        m_registry = wl_display_get_registry(m_display.value());
        if (m_registry == nullptr) throw WlException("Unable to get the Wayland registry");
        if (wl_registry_add_listener(m_registry, &listener, &m_globals) != 0) throw WlException("Unable to listen to the Wayland registry");
        m_display.roundtrip();
    }

    RegistryConnection(const RegistryConnection&) = delete;
    RegistryConnection& operator=(const RegistryConnection&) = delete;

    ~RegistryConnection() {
        if (m_registry != nullptr) wl_registry_destroy(m_registry);
    }

    [[nodiscard]] const Globals& globals() const { return m_globals; }
    [[nodiscard]] WlDisplay& display() { return m_display; }
    [[nodiscard]] wl_registry* registry() const { return m_registry; }
};

struct Offer {
    Protocol protocol;
    void* proxy;
    std::set<std::string> mimeTypes;

    Offer(Protocol protocol, void* proxy) : protocol(protocol), proxy(proxy) {}
    Offer(const Offer&) = delete;
    Offer& operator=(const Offer&) = delete;

    ~Offer() {
        if (protocol == Protocol::Ext)
            ext_data_control_offer_v1_destroy(static_cast<ext_data_control_offer_v1*>(proxy));
        else
            zwlr_data_control_offer_v1_destroy(static_cast<zwlr_data_control_offer_v1*>(proxy));
    }
};

struct DeviceState {
    std::map<void*, std::shared_ptr<Offer>> offers;
    std::shared_ptr<Offer> selection;
    bool receivedSelection {};
    bool finished {};
    bool discardOffers {};
    std::exception_ptr error;

    void addOffer(Protocol offerProtocol, void* proxy);
    void setSelection(void* proxy) {
        receivedSelection = true;
        if (discardOffers || proxy == nullptr) {
            selection.reset();
            return;
        }
        auto found = offers.find(proxy);
        if (found == offers.end()) {
            error = std::make_exception_ptr(WlException("Unknown Wayland clipboard offer"));
            return;
        }
        selection = std::move(found->second);
        offers.erase(found);
    }
};

static void onExtOfferMime(void* data, ext_data_control_offer_v1*, const char* mime) {
    if (mime != nullptr) static_cast<Offer*>(data)->mimeTypes.emplace(mime);
}

static void onWlrOfferMime(void* data, zwlr_data_control_offer_v1*, const char* mime) {
    if (mime != nullptr) static_cast<Offer*>(data)->mimeTypes.emplace(mime);
}

static constexpr ext_data_control_offer_v1_listener extOfferListener {
        .offer = &onExtOfferMime,
};

static constexpr zwlr_data_control_offer_v1_listener wlrOfferListener {
        .offer = &onWlrOfferMime,
};

void DeviceState::addOffer(Protocol offerProtocol, void* proxy) {
    if (discardOffers) {
        if (offerProtocol == Protocol::Ext)
            ext_data_control_offer_v1_destroy(static_cast<ext_data_control_offer_v1*>(proxy));
        else
            zwlr_data_control_offer_v1_destroy(static_cast<zwlr_data_control_offer_v1*>(proxy));
        return;
    }

    auto offer = std::make_shared<Offer>(offerProtocol, proxy);
    auto* offerState = offer.get();
    int result = offerProtocol == Protocol::Ext ? ext_data_control_offer_v1_add_listener(static_cast<ext_data_control_offer_v1*>(proxy), &extOfferListener, offerState)
                                                : zwlr_data_control_offer_v1_add_listener(static_cast<zwlr_data_control_offer_v1*>(proxy), &wlrOfferListener, offerState);
    if (result != 0) {
        error = std::make_exception_ptr(WlException("Unable to listen to Wayland clipboard offer"));
        return;
    }
    offers.emplace(proxy, std::move(offer));
}

static void onExtDataOffer(void* data, ext_data_control_device_v1*, ext_data_control_offer_v1* offer) {
    static_cast<DeviceState*>(data)->addOffer(Protocol::Ext, offer);
}

static void onExtSelection(void* data, ext_data_control_device_v1*, ext_data_control_offer_v1* offer) {
    static_cast<DeviceState*>(data)->setSelection(offer);
}

static void onExtFinished(void* data, ext_data_control_device_v1*) {
    static_cast<DeviceState*>(data)->finished = true;
}
static void onExtPrimarySelection(void* data, ext_data_control_device_v1*, ext_data_control_offer_v1* offer) {
    static_cast<DeviceState*>(data)->offers.erase(offer);
}

static constexpr ext_data_control_device_v1_listener extDeviceListener {
        .data_offer = &onExtDataOffer,
        .selection = &onExtSelection,
        .finished = &onExtFinished,
        .primary_selection = &onExtPrimarySelection,
};

static void onWlrDataOffer(void* data, zwlr_data_control_device_v1*, zwlr_data_control_offer_v1* offer) {
    static_cast<DeviceState*>(data)->addOffer(Protocol::Wlr, offer);
}

static void onWlrSelection(void* data, zwlr_data_control_device_v1*, zwlr_data_control_offer_v1* offer) {
    static_cast<DeviceState*>(data)->setSelection(offer);
}

static void onWlrFinished(void* data, zwlr_data_control_device_v1*) {
    static_cast<DeviceState*>(data)->finished = true;
}
static void onWlrPrimarySelection(void* data, zwlr_data_control_device_v1*, zwlr_data_control_offer_v1* offer) {
    static_cast<DeviceState*>(data)->offers.erase(offer);
}

static constexpr zwlr_data_control_device_v1_listener wlrDeviceListener {
        .data_offer = &onWlrDataOffer,
        .selection = &onWlrSelection,
        .finished = &onWlrFinished,
        .primary_selection = &onWlrPrimarySelection,
};

static bool supported(const Globals& globals) {
    return globals.seatName != 0 && (globals.extManagerName != 0 || globals.wlrManagerName != 0);
}

bool available() {
    RegistryConnection connection;
    return supported(connection.globals());
}

static void receive(const Offer& offer, std::string_view mime, int fd) {
    std::string mimeCopy {mime};
    if (offer.protocol == Protocol::Ext)
        ext_data_control_offer_v1_receive(static_cast<ext_data_control_offer_v1*>(offer.proxy), mimeCopy.c_str(), fd);
    else
        zwlr_data_control_offer_v1_receive(static_cast<zwlr_data_control_offer_v1*>(offer.proxy), mimeCopy.c_str(), fd);
}

class ControlDevice {
    std::unique_ptr<wl_seat, decltype(&wl_seat_destroy)> m_seat {
            nullptr,
            &wl_seat_destroy,
    };
    std::unique_ptr<ext_data_control_manager_v1, decltype(&ext_data_control_manager_v1_destroy)> m_extManager {nullptr, &ext_data_control_manager_v1_destroy};
    std::unique_ptr<zwlr_data_control_manager_v1, decltype(&zwlr_data_control_manager_v1_destroy)> m_wlrManager {nullptr, &zwlr_data_control_manager_v1_destroy};
    std::unique_ptr<ext_data_control_device_v1, decltype(&ext_data_control_device_v1_destroy)> m_extDevice {nullptr, &ext_data_control_device_v1_destroy};
    std::unique_ptr<zwlr_data_control_device_v1, decltype(&zwlr_data_control_device_v1_destroy)> m_wlrDevice {nullptr, &zwlr_data_control_device_v1_destroy};

public:
    explicit ControlDevice(RegistryConnection& connection, DeviceState& state) {
        const auto& globals = connection.globals();
        auto* registry = connection.registry();
        m_seat.reset(static_cast<wl_seat*>(wl_registry_bind(registry, globals.seatName, &wl_seat_interface, std::min(globals.seatVersion, 1u))));
        if (!m_seat) throw WlException("Unable to bind Wayland seat");

        if (globals.extManagerName != 0) {
            m_extManager.reset(static_cast<ext_data_control_manager_v1*>(wl_registry_bind(registry, globals.extManagerName, &ext_data_control_manager_v1_interface, 1)));
            if (!m_extManager) throw WlException("Unable to bind Wayland data-control manager");
            m_extDevice.reset(ext_data_control_manager_v1_get_data_device(m_extManager.get(), m_seat.get()));
            if (!m_extDevice || ext_data_control_device_v1_add_listener(m_extDevice.get(), &extDeviceListener, &state) != 0) throw WlException("Unable to create Wayland data-control device");
        } else {
            m_wlrManager.reset(static_cast<zwlr_data_control_manager_v1*>(wl_registry_bind(registry, globals.wlrManagerName, &zwlr_data_control_manager_v1_interface, 1)));
            if (!m_wlrManager) throw WlException("Unable to bind Wayland data-control manager");
            m_wlrDevice.reset(zwlr_data_control_manager_v1_get_data_device(m_wlrManager.get(), m_seat.get()));
            if (!m_wlrDevice || zwlr_data_control_device_v1_add_listener(m_wlrDevice.get(), &wlrDeviceListener, &state) != 0) throw WlException("Unable to create Wayland data-control device");
        }
    }

    [[nodiscard]] ext_data_control_source_v1* createExtSource() const { return m_extManager ? ext_data_control_manager_v1_create_data_source(m_extManager.get()) : nullptr; }

    [[nodiscard]] zwlr_data_control_source_v1* createWlrSource() const { return m_wlrManager ? zwlr_data_control_manager_v1_create_data_source(m_wlrManager.get()) : nullptr; }

    void setSelection(ext_data_control_source_v1* source) const { ext_data_control_device_v1_set_selection(m_extDevice.get(), source); }
    void setSelection(zwlr_data_control_source_v1* source) const { zwlr_data_control_device_v1_set_selection(m_wlrDevice.get(), source); }
};

static ClipboardContent readOffer(RegistryConnection& connection, const std::shared_ptr<Offer>& offer, const std::string& requestedMime) {
    if (!offer) return {};

    std::vector<std::string_view> offeredTypes;
    offeredTypes.reserve(offer->mimeTypes.size());
    for (const auto& mime : offer->mimeTypes)
        offeredTypes.emplace_back(mime);

    PipeFd pipe;
    FdStream stream {pipe};
    auto request = [&](const MimeType& type) -> std::istream& {
        receive(*offer, type.name(), pipe.writeFd());
        connection.display().roundtrip();
        pipe.closeWrite();
        return stream;
    };

    auto content = MimeType::decode(offeredTypes, request, requestedMime);
    std::vector<std::string> mimes(offeredTypes.begin(), offeredTypes.end());
    content.makeTypesAvailable(mimes);
    return content;
}

ClipboardContent readClipboard(const std::string& requestedMime) {
    RegistryConnection connection;
    if (!supported(connection.globals())) return {};

    DeviceState state;
    ControlDevice device {connection, state};
    connection.display().roundtrip();
    if (state.error) std::rethrow_exception(state.error);
    auto offer = state.selection;
    return readOffer(connection, offer, requestedMime);
}

void watchClipboard(const WatchGuiContext& context) {
    RegistryConnection connection;
    if (!supported(connection.globals())) throw WlException("Wayland data-control is unavailable for clipboard monitoring");

    DeviceState state;
    ControlDevice device {connection, state};
    connection.display().roundtrip();
    while (!state.finished) {
        if (state.error) std::rethrow_exception(state.error);
        if (state.receivedSelection) {
            state.receivedSelection = false;
            // Transfers dispatch events too, so retain the offer if a new selection replaces it.
            auto offer = state.selection;
            auto content = readOffer(connection, offer, context.requested_mime);
            if (!context.on_change(content)) return;
        } else {
            connection.display().dispatch();
        }
    }
}

struct SourceState {
    const ClipboardContent& clipboard;
    bool cancelled {};
    std::exception_ptr error;

    void send(const char* mime, int rawFd) noexcept {
        Fd fd {rawFd};
        try {
            FdStream stream {fd};
            stream.exceptions(std::ios::badbit | std::ios::failbit);
            if (!MimeType::encode(clipboard, mime, stream)) throw WlException("Unable to encode Wayland clipboard data as ", mime);
            stream.flush();
        } catch (...) {
            error = std::current_exception();
        }
    }
};

static void onExtSend(void* data, ext_data_control_source_v1*, const char* mime, std::int32_t fd) {
    static_cast<SourceState*>(data)->send(mime, fd);
}

static void onExtCancelled(void* data, ext_data_control_source_v1*) {
    static_cast<SourceState*>(data)->cancelled = true;
}

static constexpr ext_data_control_source_v1_listener extSourceListener {
        .send = &onExtSend,
        .cancelled = &onExtCancelled,
};

static void onWlrSend(void* data, zwlr_data_control_source_v1*, const char* mime, std::int32_t fd) {
    static_cast<SourceState*>(data)->send(mime, fd);
}

static void onWlrCancelled(void* data, zwlr_data_control_source_v1*) {
    static_cast<SourceState*>(data)->cancelled = true;
}

static constexpr zwlr_data_control_source_v1_listener wlrSourceListener {
        .send = &onWlrSend,
        .cancelled = &onWlrCancelled,
};

bool serveClipboard(const ClipboardContent& clipboard) {
    RegistryConnection connection;
    if (!supported(connection.globals())) return false;

    DeviceState deviceState;
    deviceState.discardOffers = true;
    ControlDevice device {connection, deviceState};
    SourceState sourceState {.clipboard = clipboard, .error = {}};
    std::unique_ptr<ext_data_control_source_v1, decltype(&ext_data_control_source_v1_destroy)> extSource {nullptr, &ext_data_control_source_v1_destroy};
    std::unique_ptr<zwlr_data_control_source_v1, decltype(&zwlr_data_control_source_v1_destroy)> wlrSource {nullptr, &zwlr_data_control_source_v1_destroy};

    if (connection.globals().extManagerName != 0) {
        extSource.reset(device.createExtSource());
        if (!extSource || ext_data_control_source_v1_add_listener(extSource.get(), &extSourceListener, &sourceState) != 0) throw WlException("Unable to create Wayland data-control source");
        MimeType::forEachSupporting(clipboard, [&](const MimeType& mime) {
            std::string name {mime.name()};
            ext_data_control_source_v1_offer(extSource.get(), name.c_str());
        });
        device.setSelection(extSource.get());
    } else {
        wlrSource.reset(device.createWlrSource());
        if (!wlrSource || zwlr_data_control_source_v1_add_listener(wlrSource.get(), &wlrSourceListener, &sourceState) != 0) throw WlException("Unable to create Wayland data-control source");
        MimeType::forEachSupporting(clipboard, [&](const MimeType& mime) {
            std::string name {mime.name()};
            zwlr_data_control_source_v1_offer(wlrSource.get(), name.c_str());
        });
        device.setSelection(wlrSource.get());
    }

    connection.display().roundtrip();
    if (sourceState.error) std::rethrow_exception(sourceState.error);
    if (deviceState.finished || sourceState.cancelled) throw WlException("Wayland data-control selection was rejected");

    kill(getppid(), SIGUSR1);

    while (!sourceState.cancelled && !deviceState.finished) {
        connection.display().dispatch();
        if (sourceState.error) std::rethrow_exception(sourceState.error);
    }
    return true;
}

} // namespace WaylandDataControl
