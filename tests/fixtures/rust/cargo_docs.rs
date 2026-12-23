#![doc = include_str!("../guide.md")]
#![cfg_attr(docsrs, feature(doc_cfg))]
#![cfg_attr(feature = "default-api", doc = "See [default_api].")]
#![cfg_attr(feature = "extra", doc = "See [optional_api].")]

#[cfg(feature = "default-api")]
pub fn default_api() {}
#[cfg(feature = "extra")]
pub fn optional_api() {}

// The consumer configuration and the explicit command-line flag must arrive together.
#[cfg(all(
    doc,
    any(consumer_doc, explicit_doc),
    not(all(consumer_doc, explicit_doc))
))]
compile_error!("documentation settings missing");
#[cfg(all(doc, docsrs))]
compile_error!("docsrs cfg was enabled automatically");
